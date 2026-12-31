import contextlib
import sys
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING
lazy import asyncio

lazy import anyio
lazy from packaging.version import Version
lazy from playwright.async_api import Error

if TYPE_CHECKING:
    import loguru
    from playwright.async_api import Browser, BrowserContext, Page


_POLL_INTERVAL = 0.5
# Chromium 4db5a5c exempts focus-emulated pages from Viz's undrawn frame throttle.
_FIXED_VERSION = "162.0.8232.0"


def windows_chromium(context: BrowserContext) -> Browser | None:
    browser = context.browser
    if sys.platform == "win32" and browser is not None and browser.browser_type.name == "chromium":
        return browser
    return None


@contextlib.asynccontextmanager
async def paint_window(page: Page, log: loguru.Logger, *, activate: bool) -> AsyncGenerator[None]:
    """Keep input responsive without restoring a minimized browser or activating a lone tab."""
    browser = windows_chromium(page.context)
    if browser is None:
        if activate:
            await page.bring_to_front()
        yield
        return
    if Version(browser.version) >= Version(_FIXED_VERSION):
        yield
        return

    try:
        session = await page.context.new_cdp_session(page)
    except Error:
        if not page.is_closed():
            log.warning("Cannot monitor the paint window; keep the browser unminimized")
        yield
        return

    capturing = False

    async def acknowledge(frame: dict[str, object]) -> None:
        # A last frame may already be queued when the tab or session closes.
        with contextlib.suppress(Error):
            await session.send("Page.screencastFrameAck", {"sessionId": frame["sessionId"]})

    async def update() -> bool:
        nonlocal capturing
        info = await session.send("Browser.getWindowForTarget")
        minimized = info["bounds"]["windowState"] == "minimized"
        if minimized and not capturing:
            # A frame consumer keeps Viz running. Never retain or decode the images.
            await session.send(
                "Page.startScreencast",
                {"format": "jpeg", "quality": 10, "maxWidth": 64, "maxHeight": 36, "everyNthFrame": 60},
            )
            capturing = True
        elif not minimized and capturing:
            await session.send("Page.stopScreencast")
            capturing = False
        return minimized

    scope = anyio.CancelScope()
    ready = anyio.Event()

    async def watch() -> None:
        with scope:
            try:
                minimized = await update()
                if activate and not minimized:
                    await page.bring_to_front()
                ready.set()
                while not page.is_closed():
                    await anyio.sleep(_POLL_INTERVAL)
                    await update()
            except Error:
                if not page.is_closed():
                    log.warning("Paint window monitoring stopped; keep the browser unminimized")
            finally:
                ready.set()
                session.remove_listener("Page.screencastFrame", acknowledge)
                with anyio.move_on_after(2, shield=True), contextlib.suppress(Error):
                    if capturing:
                        await session.send("Page.stopScreencast")
                with anyio.move_on_after(2, shield=True), contextlib.suppress(Error):
                    await session.detach()

    session.on("Page.screencastFrame", acknowledge)
    # Keep the batch's original exceptions (including unknown submission outcomes) ungrouped.
    task = asyncio.create_task(watch())
    try:
        await ready.wait()
        yield
    finally:
        scope.cancel()
        with anyio.CancelScope(shield=True):
            await task
