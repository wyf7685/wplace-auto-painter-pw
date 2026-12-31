"""Playwright and Browser lifecycle management.

Architecture
------------
* Per event loop, one :class:`playwright.async_api.Playwright` instance is shared across
  all browser acquisitions and is started lazily on first use.
* Each ``get_browser()`` invocation launches a **fresh** browser process and
  closes it when the context exits, matching the original semantics.
* Usage is tracked via ``state.in_use``.  When the counter drops to zero the idle
  timer is armed.  If no new browser is requested within
  ``PLAYWRIGHT_IDLE_TIMEOUT`` seconds the Playwright instance is stopped to
  reclaim memory.  It will be restarted transparently on the next call.
* ``get_browser()`` and ``get_persistent_context()`` require an active
  ``create_playwright_context()`` in the calling task, inherited by child tasks.
* Lifecycle contexts on the same event loop share the idle shutdown task.
  The last context waits for final cleanup, shielded from AnyIO cancellation.

Idle shutdown
-------------
1. ``state.idle_event`` is set every time ``state.in_use`` drops to 0.
2. ``shutdown_idle_playwright_loop`` waits for that event, then sleeps only
   as long as necessary to reach the deadline (``state.last_use_ended +
   PLAYWRIGHT_IDLE_TIMEOUT``).
3. If the browser was used again during the sleep the in-use counter is
   non-zero and/or ``state.last_use_ended`` has been updated, so the loop simply
   restarts without shutting down.
"""

import asyncio
import contextlib
import dataclasses
import functools
import time
from collections.abc import AsyncGenerator
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
lazy from playwright._impl._errors import TargetClosedError
lazy from playwright._impl._errors import TimeoutError as PlaywrightTimeoutError
lazy from playwright.async_api import (
    Browser,
    BrowserContext,
    BrowserType,
    ProxySettings,
    ViewportSize,
    async_playwright,
)

lazy from app.config import BrowserType as ConfigBrowserType
lazy from app.config import GlobalConfig
lazy from app.exception import BrowserNotAvailable
lazy from app.log import escape_tag, logger
lazy from app.proxy import parse_proxy

lazy from .const import PLAYWRIGHT_IDLE_TIMEOUT
lazy from .install import install_playwright_browser, setup_playwright_env

if TYPE_CHECKING:
    from playwright.async_api import Playwright
else:
    Playwright = object


@dataclasses.dataclass
class _PlaywrightState:
    instance: Playwright | None = None
    in_use: int = 0
    last_use_ended: float = 0.0
    instance_lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)
    idle_event: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    context_users: int = 0
    context_lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)
    shutdown_loop_task: asyncio.Task[None] | None = None
    shutdown_loop_cancel_scope: anyio.CancelScope | None = None


_pw_states: dict[asyncio.AbstractEventLoop, _PlaywrightState] = {}


@dataclasses.dataclass
class _PlaywrightContext:
    state: _PlaywrightState
    active: bool = True


_playwright_context: ContextVar[_PlaywrightContext | None] = ContextVar("playwright_context", default=None)


def _cleanup_states() -> None:
    """Clean up _PlaywrightState entries for event loops that have been closed."""
    dead_loops = {loop for loop in _pw_states if loop.is_closed()}
    for loop in dead_loops:
        logger.opt(colors=True).debug(f"Cleaning up Playwright state for dead loop <c>{escape_tag(repr(loop))}</>")
        del _pw_states[loop]


def _get_state() -> _PlaywrightState:
    _cleanup_states()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        raise RuntimeError("Playwright state can only be accessed from an async context") from None

    if loop not in _pw_states:
        _pw_states[loop] = _PlaywrightState()
    return _pw_states[loop]


async def _ensure_playwright() -> Playwright:
    """Return the shared Playwright instance, starting and probing/installing the browser if needed."""
    state = _get_state()
    async with state.instance_lock:
        if state.instance is not None:
            return state.instance

        setup_playwright_env()
        logger.debug("Starting Playwright...")
        pw: Playwright | None = await async_playwright().start()
        try:
            browser_name, _ = _resolve_browser_type()
            browser_type: BrowserType = getattr(pw, browser_name)
            try:
                probe = await browser_type.launch(headless=True)
                await probe.close()
                logger.debug(f"Playwright browser {browser_name!r} is available.")
            except Exception as exc:
                logger.warning(f"Browser {browser_name!r} not found\n{exc}")
                logger.warning("Attempting automatic installation...")
                with anyio.CancelScope(shield=True):
                    await pw.stop()
                pw = None
                if not await install_playwright_browser(browser_name):
                    raise BrowserNotAvailable(f"Failed to install Playwright browser: {browser_name!r}") from exc
                pw = await async_playwright().start()
                logger.debug(f"Playwright restarted after installing {browser_name!r}.")

        except BaseException:
            if pw is not None and state.instance is not pw:
                with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                    await pw.stop()
            raise
        else:
            state.instance = pw
            return pw


def _resolve_browser_type() -> tuple[str, str | None]:
    """Map channel aliases (chrome, msedge) to the underlying engine name."""
    browser = GlobalConfig.load().browser
    if browser in (ConfigBrowserType.CHROME, ConfigBrowserType.MSEDGE):
        return ConfigBrowserType.CHROMIUM.value, browser.value
    return browser.value, None


def proxy_settings() -> ProxySettings | None:
    proxy = GlobalConfig.load().proxy
    if proxy is None:
        return None

    parsed = parse_proxy(proxy)
    scheme = parsed.scheme
    hostname = parsed.hostname

    host_display = f"[{hostname}]" if ":" in hostname else hostname
    port = parsed.port
    if port is None and (parsed.username is not None or parsed.password is not None):
        port = parsed.effective_port
    server = f"{scheme}://{host_display}:{port}" if port is not None else f"{scheme}://{host_display}"

    settings: ProxySettings = {"server": server}
    if parsed.username is not None:
        settings["username"] = parsed.username
    if parsed.password is not None:
        settings["password"] = parsed.password
    return settings


async def _get_browser_type() -> tuple[BrowserType, str, str | None]:
    pw = await _ensure_playwright()
    name, channel = _resolve_browser_type()
    return getattr(pw, name), name, channel


async def _acquire_browser_type(caller: str) -> tuple[BrowserType, str, str | None, str]:
    playwright_context = _playwright_context.get()
    if playwright_context is None or not playwright_context.active or playwright_context.state is not _get_state():
        raise RuntimeError(f"{caller}() must be called inside create_playwright_context()")
    browser_type, name, channel = await _get_browser_type()
    display = f"{name} ({channel})" if channel else name
    return browser_type, name, channel, display


@contextlib.asynccontextmanager
async def _hold_browser() -> AsyncGenerator[None]:
    """Increment the active browser counter for the duration of the context."""
    state = _get_state()
    state.in_use += 1
    try:
        yield
    finally:
        state.in_use -= 1
        state.last_use_ended = time.monotonic()
        if state.in_use == 0:
            state.idle_event.set()


@contextlib.asynccontextmanager
async def get_browser(*, headless: bool = False) -> AsyncGenerator[Browser]:
    """Yield a freshly launched Browser inside an active `create_playwright_context`."""
    browser_type, _name, channel, display = await _acquire_browser_type("get_browser")
    logger.opt(colors=True).debug(f"Launching browser <g>{display}</> with <c>headless</>=<y>{headless}</>")

    browser: Browser = await browser_type.launch(
        channel=channel,
        headless=headless,
        proxy=proxy_settings(),
    )
    async with _hold_browser(), browser:
        yield browser


@contextlib.asynccontextmanager
async def get_persistent_context(
    user_data_dir: Path,
    viewport: ViewportSize | None = None,
    *,
    headless: bool = False,
) -> AsyncGenerator[BrowserContext]:
    """Launch a persistent browser context inside an active Playwright lifecycle."""
    browser_type, name, channel, display = await _acquire_browser_type("get_persistent_context")
    user_data_dir = user_data_dir.joinpath(name if not channel else f"{name}_{channel}")
    logger.opt(colors=True).debug(
        f"Launching persistent context for <g>{display}</> at <i><y>{escape_tag(str(user_data_dir))}</></>"
    )

    context = await browser_type.launch_persistent_context(
        user_data_dir=user_data_dir,
        channel=channel,
        headless=headless,
        proxy=proxy_settings(),
        viewport=viewport,
        java_script_enabled=True,
    )
    async with _hold_browser():
        try:
            yield context
        finally:
            # Closing the last tab can race disposal. Never replace the operation's outcome with that race.
            with anyio.CancelScope(shield=True), contextlib.suppress(TargetClosedError):
                await context.close()


async def shutdown_playwright() -> None:
    """Stop the shared Playwright instance. Safe to call even if not running."""
    state = _get_state()
    async with state.instance_lock:
        if state.instance is None:
            return
        pw, state.instance = state.instance, None

    logger.debug("Shutting down Playwright...")
    with contextlib.suppress(Exception):
        await pw.stop()
    logger.debug("Playwright stopped.")


async def shutdown_idle_playwright_loop(cancel_scope: anyio.CancelScope) -> None:
    """Stop Playwright once it remains idle for `PLAYWRIGHT_IDLE_TIMEOUT` seconds."""
    logger.debug("Idle Playwright shutdown loop started.")
    state = _get_state()
    with cancel_scope:
        while True:
            await state.idle_event.wait()
            state.idle_event.clear()

            # Sleep until the idle deadline.  _last_use_ended may advance while we
            # sleep (if the browser is used again and released), which is fine — we
            # will simply find _in_use > 0 or the deadline has not yet passed.
            deadline = state.last_use_ended + PLAYWRIGHT_IDLE_TIMEOUT
            remaining = deadline - time.monotonic()
            if remaining > 0:
                logger.debug(f"Playwright became idle; will shut down in {remaining:.0f}s if no new requests arrive.")
                await asyncio.sleep(remaining)

            # Guard: the browser may have been used again while we were sleeping.
            if state.in_use > 0:
                continue

            # Guard: _last_use_ended may have been updated (another idle cycle
            # started and our sleep did not cover the new deadline).
            if time.monotonic() < state.last_use_ended + PLAYWRIGHT_IDLE_TIMEOUT:
                continue

            if state.instance is not None:
                logger.debug(f"Playwright has been idle for {PLAYWRIGHT_IDLE_TIMEOUT}s; shutting down.")
                with anyio.CancelScope(shield=True):
                    await shutdown_playwright()


@contextlib.asynccontextmanager
async def create_playwright_context() -> AsyncGenerator[None]:
    """Provide a task-local lifecycle context for browser acquisition.

    Child tasks inherit this context only while its owner remains active.
    Nested and concurrent contexts on the same loop share one idle task.
    The final owner cancels idle waiting, awaits any in-progress shutdown,
    and completes final cleanup shielded from AnyIO cancellation.
    """
    state = _get_state()
    async with state.context_lock:
        if state.context_users == 0:
            cancel_scope = anyio.CancelScope()
            state.shutdown_loop_cancel_scope = cancel_scope
            state.shutdown_loop_task = asyncio.create_task(shutdown_idle_playwright_loop(cancel_scope))
        state.context_users += 1

    context = _PlaywrightContext(state)
    token = _playwright_context.set(context)
    try:
        yield
    finally:
        context.active = False
        _playwright_context.reset(token)
        with anyio.CancelScope(shield=True):
            async with state.context_lock:
                state.context_users -= 1
                if state.context_users == 0:
                    shutdown_loop_task = state.shutdown_loop_task
                    shutdown_loop_cancel_scope = state.shutdown_loop_cancel_scope
                    state.shutdown_loop_task = None
                    state.shutdown_loop_cancel_scope = None
                    assert shutdown_loop_task is not None
                    assert shutdown_loop_cancel_scope is not None
                    try:
                        shutdown_loop_cancel_scope.cancel()
                        await shutdown_loop_task
                    finally:
                        await shutdown_playwright()


@functools.cache
def pw_timeout_error() -> type[PlaywrightTimeoutError]:
    return PlaywrightTimeoutError
