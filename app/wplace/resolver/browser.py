import contextlib
from collections.abc import AsyncGenerator, Generator
from typing import Literal

from pydantic import BaseModel, ConfigDict
lazy import anyio
lazy from playwright.async_api import Error as PlaywrightError
lazy from playwright.async_api import Page

from app.exception import ResolveFailed
lazy from app.browser import get_browser
lazy from app.const import assets
lazy from app.log import logger

from .backoff import temporarily_unavailable
lazy from ..script_data import ScriptModules

WPLACE_URL = "https://wplace.live/"
CHUNK_DISCOVERY_TIMEOUT = 30
MODULE_VERIFY_TIMEOUT = 30


class _ChunkDiscoveryResult(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    chunk_names: list[str]
    resource: str | None = None
    status: int | None = None
    retry_after: str | None = None


class _ModuleVerifyFailure(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    role: Literal["painter", "worker", "season", "mapState"]
    kind: Literal["import", "export", "type"]
    module_path: str
    detail: str


class _ModuleVerifyResult(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    failures: list[_ModuleVerifyFailure]


@contextlib.contextmanager
def page_errors() -> Generator[None]:
    """Defer resolution when the anonymous WPlace page fails or times out."""
    try:
        yield
    except (PlaywrightError, TimeoutError) as exc:
        raise temporarily_unavailable(WPLACE_URL) from exc


@contextlib.asynccontextmanager
async def resolver_page() -> AsyncGenerator[Page]:
    """Open an anonymous WPlace page whose module graph is ready for evaluation.

    Only browser setup and teardown failures are mapped to a cooldown; errors
    raised by the caller's block propagate unchanged.
    """
    body_error: BaseException | None = None
    try:
        async with (
            get_browser(headless=True) as browser,
            await browser.new_context() as context,
            await context.new_page() as page,
        ):
            response = await page.goto(WPLACE_URL, wait_until="domcontentloaded", timeout=60_000)
            if response is None:
                raise temporarily_unavailable(WPLACE_URL)
            if not response.ok:
                raise temporarily_unavailable(
                    WPLACE_URL, status=response.status, retry_after=response.headers.get("retry-after")
                )
            await page.wait_for_load_state("load", timeout=60_000)
            await page.wait_for_selector('head link[rel="modulepreload"]', state="attached", timeout=30_000)
            try:
                yield page
            except BaseException as exc:
                body_error = exc
                raise
    except (PlaywrightError, TimeoutError) as exc:
        if exc is body_error:
            raise
        raise temporarily_unavailable(WPLACE_URL) from exc


async def discover_chunk_names(page: Page) -> set[str]:
    logger.debug("Discovering JS chunks from the browser dependency graph...")
    with page_errors(), anyio.fail_after(CHUNK_DISCOVERY_TIMEOUT):
        result = _ChunkDiscoveryResult.model_validate(await page.evaluate(assets.chunk_discovery()))
    if result.resource is not None:
        raise temporarily_unavailable(result.resource, status=result.status, retry_after=result.retry_after)
    if not result.chunk_names:
        raise ResolveFailed("no JS chunks found in browser dependency graph")

    chunk_names = set(result.chunk_names)
    logger.opt(colors=True).debug(f"Found <y>{len(chunk_names)}</> JS chunks")
    return chunk_names


async def verify_modules(page: Page, modules: ScriptModules) -> None:
    """Import resolved modules in the discovery page and check the paint_btn.ts contract."""
    logger.debug("Verifying resolved JS module contracts in browser...")
    with page_errors(), anyio.fail_after(MODULE_VERIFY_TIMEOUT):
        raw = await page.evaluate(assets.module_verify(), modules.model_dump(by_alias=True))
    result = _ModuleVerifyResult.model_validate(raw)
    if not result.failures:
        logger.debug("Verified resolved JS module contracts in browser")
        return

    contract_failures = [failure for failure in result.failures if failure.kind != "import"]
    if contract_failures:
        details = "; ".join(f"{failure.role} ({failure.kind}): {failure.detail}" for failure in contract_failures)
        raise ResolveFailed(f"resolved JS module verification failed: {details}")

    first = result.failures[0]
    logger.warning(
        "Failed to import resolved JS module in browser; role={}; module={}; detail={}",
        first.role,
        first.module_path,
        first.detail,
    )
    raise temporarily_unavailable(first.module_path)
