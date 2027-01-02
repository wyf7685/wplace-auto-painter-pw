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
import re
import sys
import time
from collections.abc import AsyncGenerator
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING
lazy import shlex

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
lazy from playwright.async_api import Error as PlaywrightError

lazy from app.config import BrowserType as ConfigBrowserType
lazy from app.config import GlobalConfig
lazy from app.exception import BrowserNotAvailable
lazy from app.log import escape_tag, logger
lazy from app.proxy import parse_proxy

lazy from .const import PLAYWRIGHT_IDLE_TIMEOUT
lazy from .install import (
    check_installation,
    dependency_install_command,
    install_playwright_browser,
    setup_playwright_env,
)
lazy from .profile import prepare_profile

if TYPE_CHECKING:
    from playwright.async_api import Playwright
else:
    Playwright = object


@dataclasses.dataclass(frozen=True, slots=True)
class _BrowserFailure:
    browser: tuple[str, str | None]
    message: str


@dataclasses.dataclass
class _PlaywrightState:
    instance: Playwright | None = None
    ready_browser: tuple[str, str | None] | None = None
    failure: _BrowserFailure | None = None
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


def _launch_channel(name: str, channel: str | None, *, headless: bool) -> str | None:
    # Select the full Chromium binary without changing the managed profile identity.
    return "chromium" if headless and name == "chromium" and channel is None else channel


# Chrome for Testing reports missing libraries through the Linux loader instead.
_MISSING_SHARED_LIBRARY = re.compile(
    r"error while loading shared libraries: [^:\r\n]+\.so(?:\.[^:\s]+)?: "
    r"cannot open shared object file: No such file or directory"
)


def _missing_dependencies(message: str) -> bool:
    if "Host system is missing dependencies" in message:
        return True
    return sys.platform == "linux" and _MISSING_SHARED_LIBRARY.search(message) is not None


@dataclasses.dataclass(frozen=True, slots=True)
class _InstallRequired:
    reason: str
    dependencies_only: bool = False


async def _probe_browser(browser_type: BrowserType, name: str, channel: str | None) -> _InstallRequired | None:
    """Return an installable failure, or raise if installation cannot fix the launch."""
    if channel is None:
        missing = await anyio.to_thread.run_sync(check_installation, name, browser_type.executable_path)
        if missing:
            return _InstallRequired(missing)
    try:
        probe = await browser_type.launch(channel=_launch_channel(name, channel, headless=True), headless=True)
    except PlaywrightError as exc:
        if channel is not None:
            raise BrowserNotAvailable(f"Cannot launch system browser {channel!r}: {exc}") from exc
        if "Executable doesn't exist" in exc.message:
            return _InstallRequired(exc.message)
        if _missing_dependencies(exc.message):
            return _InstallRequired(exc.message, dependencies_only=sys.platform == "linux")
        raise BrowserNotAvailable(f"Cannot launch {name!r}: {exc}") from exc
    with anyio.CancelScope(shield=True):
        await probe.close()
    return None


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


async def _ensure_browser(browser_type: BrowserType, name: str, channel: str | None) -> None:
    missing = await _probe_browser(browser_type, name, channel)
    if missing and not missing.dependencies_only:
        logger.warning(f"{missing.reason}\nAttempting automatic installation...")
        if not await install_playwright_browser(name):
            raise BrowserNotAvailable(f"Failed to install Playwright browser: {name!r}")
        missing = await _probe_browser(browser_type, name, channel)
    if missing and missing.dependencies_only:
        logger.warning(f"{missing.reason}\nAttempting to install system dependencies...")
        if await install_playwright_browser(name, dependencies_only=True):
            missing = await _probe_browser(browser_type, name, channel)
        if missing and missing.dependencies_only:
            command = shlex.join(dependency_install_command(name))
            raise BrowserNotAvailable(
                f"Missing system dependencies for {name!r}: {missing.reason}\n"
                f"Run this command in a terminal with administrator privileges, then restart the task:\n{command}"
            )
    if missing:
        raise BrowserNotAvailable(f"Browser {name!r} still unavailable after installation: {missing.reason}")


async def _start_playwright() -> Playwright:
    setup_playwright_env()
    logger.debug("Starting Playwright...")
    try:
        return await async_playwright().start()
    except Exception as exc:
        # Playwright also raises a plain Exception on EOF during the driver handshake.
        raise BrowserNotAvailable(f"Cannot start Playwright driver: {exc}") from exc


async def _get_browser_type() -> tuple[BrowserType, str, str | None]:
    state = _get_state()
    async with state.instance_lock:
        browser = _resolve_browser_type()
        name, channel = browser
        if state.failure is not None:
            if state.failure.browser == browser:
                raise BrowserNotAvailable(state.failure.message)
            state.failure = None
        try:
            if state.instance is None:
                state.instance = await _start_playwright()
            browser_type: BrowserType = getattr(state.instance, name)
            if state.ready_browser != browser:
                await _ensure_browser(browser_type, name, channel)
                state.ready_browser = browser
        except BrowserNotAvailable as exc:
            state.failure = _BrowserFailure(browser, str(exc))
            raise
        return browser_type, name, channel


@contextlib.asynccontextmanager
async def _acquire_browser_type(caller: str) -> AsyncGenerator[tuple[BrowserType, str, str | None, str]]:
    playwright_context = _playwright_context.get()
    if playwright_context is None or not playwright_context.active or playwright_context.state is not _get_state():
        raise RuntimeError(f"{caller}() must be called inside create_playwright_context()")
    # A new channel may need a long installation even if the driver was previously idle.
    state = playwright_context.state
    state.in_use += 1
    try:
        browser_type, name, channel = await _get_browser_type()
        display = f"{name} ({channel})" if channel else name
        yield browser_type, name, channel, display
    finally:
        state.in_use -= 1
        state.last_use_ended = time.monotonic()
        if state.in_use == 0:
            state.idle_event.set()


@contextlib.asynccontextmanager
async def get_browser(*, headless: bool = False) -> AsyncGenerator[Browser]:
    """Yield a freshly launched Browser inside an active `create_playwright_context`."""
    async with _acquire_browser_type("get_browser") as (browser_type, name, channel, display):
        logger.opt(colors=True).debug(f"Launching browser <g>{display}</> with <c>headless</>=<y>{headless}</>")
        async with await browser_type.launch(
            channel=_launch_channel(name, channel, headless=headless), headless=headless, proxy=proxy_settings()
        ) as browser:
            yield browser


@contextlib.asynccontextmanager
async def get_persistent_context(
    user_data_dir: Path,
    viewport: ViewportSize | None = None,
    *,
    headless: bool = False,
) -> AsyncGenerator[BrowserContext]:
    """Launch a persistent browser context inside an active Playwright lifecycle."""
    async with _acquire_browser_type("get_persistent_context") as (browser_type, name, channel, display):
        user_data_dir = await prepare_profile(user_data_dir, name, channel, browser_type.executable_path)
        logger.opt(colors=True).debug(
            f"Launching persistent context for <g>{display}</> at <i><y>{escape_tag(str(user_data_dir))}</></>"
        )
        context = await browser_type.launch_persistent_context(
            user_data_dir=user_data_dir,
            channel=_launch_channel(name, channel, headless=headless),
            headless=headless,
            proxy=proxy_settings(),
            viewport=viewport,
            java_script_enabled=True,
        )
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
        state.ready_browser = None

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
                    # Failures belong to this run, not to a driver that can shut down while idle.
                    state.failure = None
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
