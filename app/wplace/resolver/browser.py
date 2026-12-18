import contextlib
from collections.abc import AsyncGenerator, Generator
from typing import Literal

from pydantic import BaseModel, ConfigDict
lazy import anyio
lazy from playwright.async_api import Error as PlaywrightError
lazy from playwright.async_api import Page

from app.exception import ResolveFailed
lazy from app.browser import get_browser
lazy from app.log import logger

from .backoff import temporarily_unavailable
lazy from ..script_data import ScriptModules

WPLACE_URL = "https://wplace.live/"
CHUNK_DISCOVERY_TIMEOUT = 30
MODULE_VERIFY_TIMEOUT = 30

CHUNK_DISCOVERY_SCRIPT = r"""(async () => {
    const immutablePrefix = "/_app/immutable/";
    const dependencyPattern = /(?:\.\.\/|\.\/)(?:chunks|nodes|entry)\/[A-Za-z0-9._-]+\.js/g;
    const scripts = new Set();
    const pendingNodes = [];
    const visitedNodes = new Set();

    const normalize = url => {
        const parsed = new URL(url, location.href);
        if (parsed.origin !== location.origin || !parsed.pathname.startsWith(immutablePrefix)) {
            return null;
        }
        const path = parsed.pathname.slice(immutablePrefix.length);
        return /^(?:chunks|nodes|entry)\/[A-Za-z0-9_-][A-Za-z0-9._-]*\.js$/.test(path) ? path : null;
    };

    const addScript = url => {
        const path = normalize(url);
        if (path === null || scripts.has(path)) {
            return;
        }
        scripts.add(path);
        if (path.startsWith("nodes/") && !visitedNodes.has(path)) {
            pendingNodes.push(path);
        }
    };

    for (const link of document.querySelectorAll('head link[rel="modulepreload"]')) {
        addScript(link.href);
    }

    while (pendingNodes.length > 0) {
        const nodePath = pendingNodes.shift();
        if (visitedNodes.has(nodePath)) {
            continue;
        }
        visitedNodes.add(nodePath);

        const nodeUrl = new URL(immutablePrefix + nodePath, location.origin);
        try {
            const response = await fetch(nodeUrl, {credentials: "same-origin"});
            if (!response.ok) {
                return {
                    chunk_names: [], resource: nodeUrl.href, status: response.status,
                    retry_after: response.headers.get("Retry-After")
                };
            }
            const source = await response.text();
            for (const match of source.matchAll(dependencyPattern)) {
                addScript(new URL(match[0], nodeUrl).href);
            }
        } catch {
            return {chunk_names: [], resource: nodeUrl.href};
        }
    }

    return {chunk_names: [...scripts]};
})()"""


class _ChunkDiscoveryResult(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    chunk_names: list[str]
    resource: str | None = None
    status: int | None = None
    retry_after: str | None = None


# Sync with scripts/paint_btn.ts
MODULE_VERIFY_SCRIPT = r"""async (modules) => {
    const failures = [];
    const load = async (role, ref) => {
        let ns;
        try {
            ns = await import(ref.modulePath);
        } catch (error) {
            failures.push({role, kind: "import", module_path: ref.modulePath, detail: String(error)});
            return {ok: false};
        }
        if (!(ref.exportName in ns)) {
            failures.push({role, kind: "export", module_path: ref.modulePath, detail: ref.exportName});
            return {ok: false};
        }
        return {ok: true, value: ns[ref.exportName]};
    };
    const [painter, worker, season] = await Promise.all([
        load("painter", modules.painter),
        load("worker", modules.worker),
        load("season", modules.season),
    ]);
    if (painter.ok && typeof painter.value?.paint !== "function") {
        const detail =
            typeof painter.value === "object" && painter.value !== null
                ? `paint=${typeof painter.value.paint}`
                : typeof painter.value;
        failures.push({role: "painter", kind: "type", module_path: modules.painter.modulePath, detail});
    }
    if (worker.ok && typeof worker.value !== "function") {
        failures.push({
            role: "worker",
            kind: "type",
            module_path: modules.worker.modulePath,
            detail: typeof worker.value,
        });
    }
    if (season.ok && !(Number.isInteger(season.value) && season.value >= 0)) {
        failures.push({
            role: "season",
            kind: "type",
            module_path: modules.season.modulePath,
            detail: String(season.value),
        });
    }
    return {failures};
}"""


class _ModuleVerifyFailure(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    role: Literal["painter", "worker", "season"]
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
        result = _ChunkDiscoveryResult.model_validate(await page.evaluate(CHUNK_DISCOVERY_SCRIPT))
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
        raw = await page.evaluate(MODULE_VERIFY_SCRIPT, modules.model_dump(by_alias=True))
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
