import asyncio
import functools
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
lazy import os
lazy import signal
lazy import sys
lazy import time
lazy from collections.abc import AsyncGenerator, Callable
lazy from pathlib import Path
lazy from urllib.parse import unquote, urlparse, urlsplit

lazy import anyio
lazy import playwright.async_api as pw_api
lazy from playwright._impl._driver import compute_driver_executable, get_driver_env

from app.const import DATA_DIR
from app.utils import subprocess_options, with_semaphore
lazy from app.config import GlobalConfig
lazy from app.exception import BrowserNotAvailable
lazy from app.log import escape_tag, logger

PLAYWRIGHT_BROWSERS_PATH, PLAYWRIGHT_IDLE_TIMEOUT = DATA_DIR / "playwright-browsers", 600
MIRRORS: list[tuple[str, str]] = [
    ("npmmirror", "https://registry.npmmirror.com/-/binary/playwright"),
    ("Playwright Official", "https://playwright.download.prss.microsoft.com"),
]


def setup_playwright_env() -> None:
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = path = str(PLAYWRIGHT_BROWSERS_PATH.resolve())
    logger.opt(colors=True).debug(f'<g>PLAYWRIGHT_BROWSERS_PATH</> set to "<c>{escape_tag(path)}</>"')


async def find_best_mirror(probe_timeout: float = 5.0) -> tuple[str, str] | None:
    async def probe(idx: int, item: tuple[str, str]) -> tuple[float, int, tuple[str, str]]:
        try:
            p, lp = urlparse(item[1]), asyncio.get_event_loop()
            t0, port = lp.time(), p.port or (443 if p.scheme == "https" else 80)
            _, w = await asyncio.wait_for(asyncio.open_connection(p.hostname or "", port), timeout=probe_timeout)
            w.close()
            return lp.time() - t0, idx, item
        except Exception as exc:
            logger.debug(f"Mirror {item[0]!r} unreachable: {exc}")
            return float("inf"), idx, item

    res = min(await asyncio.gather(*(probe(i, m) for i, m in enumerate(MIRRORS))), default=(float("inf"), 0, ("", "")))
    if res[0] == float("inf"):
        logger.warning("No Playwright mirror reachable; using default download URL.")
        return None
    logger.debug(f"Selected mirror {res[2][0]!r} (latency={res[0] * 1000:.0f} ms)")
    return res[2]


@with_semaphore(1)
async def install_playwright_browser(browser: str, install_timeout: float = 300.0) -> bool:
    async def read_stream(stream: asyncio.StreamReader | None, on_line: Callable[[str], None]) -> str:
        out, b = list[str](), ""

        def emit(raw: str) -> None:
            if ln := raw.strip():
                try:
                    on_line(ln)
                except UnicodeEncodeError:
                    on_line(ln.encode("ascii", "replace").decode("ascii"))
                out.append(ln)

        try:
            while stream and (chunk := await stream.read(4096)):
                b += chunk.decode(errors="replace")
                *ps, b = [b, ""] if len(b) > 65536 else b.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                for p in ps:
                    emit(p)
        except Exception as err:
            logger.opt(exception=True).error(f"Error reading stream: {err!s}")
        emit(b)
        return "\n".join(out)

    setup_playwright_env()
    PLAYWRIGHT_BROWSERS_PATH.mkdir(parents=True, exist_ok=True)
    env = get_driver_env()
    if (m := await find_best_mirror()) is not None:
        env = env | {"PLAYWRIGHT_DOWNLOAD_HOST": m[1]}
        logger.info(f"Using download mirror: {m[0]} ({m[1]})")
    logger.info(f"Installing Playwright browser: {browser!r} ...")
    try:
        exe, cli, ss = *compute_driver_executable(), sys.platform != "win32"
        null, pipe, sub = asyncio.subprocess.DEVNULL, asyncio.subprocess.PIPE, subprocess_options()
        kw: dict[str, Any] = {"stdin": null, "stdout": pipe, "stderr": pipe, "start_new_session": ss, "env": env} | sub
        with anyio.CancelScope(shield=True):
            proc = await asyncio.create_subprocess_exec(exe, cli, "install", browser, **kw)
        try:
            with anyio.fail_after(install_timeout):
                s1 = read_stream(
                    proc.stdout, lambda s: None if s.startswith("Progress:") or "|" in s or "%" in s else logger.info(s)
                )
                s2 = read_stream(proc.stderr, lambda s: logger.warning(f"Install error: {s}"))
                _, err = await asyncio.gather(s1, s2)
                await proc.wait()
        except BaseException:
            with anyio.CancelScope(shield=True):
                try:
                    if sys.platform != "win32":
                        os.killpg(proc.pid, signal.SIGKILL)
                    elif proc.returncode is None:
                        root = Path(os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows")
                        cmd = (root / "System32" / "taskkill.exe", "/PID", str(proc.pid), "/T", "/F")
                        k = await asyncio.create_subprocess_exec(*cmd, stdin=null, stdout=null, stderr=null, **sub)
                        if await k.wait() != 0 and proc.returncode is None:
                            logger.warning("Failed to terminate installer process tree: pid={}", proc.pid)
                except ProcessLookupError:
                    pass
                except OSError:
                    logger.opt(exception=True).warning("Failed to terminate installer process tree: pid={}", proc.pid)
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.kill()
                await proc.communicate()
            raise
        if proc.returncode != 0:
            logger.error(f"Playwright browser installation failed (exit {proc.returncode}):\n{err.strip()}")
            return False
    except TimeoutError:
        logger.error(f"Playwright browser installation timed out after {install_timeout:.0f}s.")
        return False
    except Exception:
        logger.exception("Unexpected error during Playwright browser installation")
        return False
    logger.success(f"Playwright browser {browser!r} installed successfully.")
    return True


@dataclass
class _PlaywrightState:
    instance: pw_api.Playwright | None = None
    in_use: int = 0
    last_use_ended: float = 0.0
    instance_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    idle_event: asyncio.Event = field(default_factory=asyncio.Event)
    context_users: int = 0
    context_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    shutdown_loop_task: asyncio.Task[None] | None = None
    shutdown_loop_cancel_scope: anyio.CancelScope | None = None


_pw_states: dict[asyncio.AbstractEventLoop, _PlaywrightState] = {}
_playwright_context: ContextVar[list[_PlaywrightState] | None] = ContextVar("playwright_context", default=None)


def _get_state() -> _PlaywrightState:
    for dead in [lp for lp in _pw_states if lp.is_closed()]:
        del _pw_states[dead]
    try:
        return _pw_states.setdefault(asyncio.get_running_loop(), _PlaywrightState())
    except RuntimeError:
        raise RuntimeError("Playwright state can only be accessed from an async context") from None


async def _ensure_playwright() -> pw_api.Playwright:
    st = _get_state()
    async with st.instance_lock:
        if st.instance is not None:
            return st.instance
        setup_playwright_env()
        pw: pw_api.Playwright | None = await pw_api.async_playwright().start()
        try:
            bn = "chromium" if (n := GlobalConfig.load().browser) in ("chrome", "msedge") else n
            bt: pw_api.BrowserType = getattr(pw, bn)
            try:
                await (await bt.launch(headless=True)).close()
            except Exception as exc:
                logger.warning(f"Browser {bn!r} not found; attempting automatic installation...\n{exc}")
                await pw.stop()
                pw = None
                if not await install_playwright_browser(bn):
                    raise BrowserNotAvailable(f"Failed to install Playwright browser: {bn!r}") from exc
                pw = await pw_api.async_playwright().start()
        except BaseException:
            if pw is not None and st.instance is not pw:
                with anyio.CancelScope(shield=True), suppress(Exception):
                    await pw.stop()
            raise
        st.instance = pw
        return pw


@functools.cache
def proxy_settings() -> pw_api.ProxySettings | None:
    if not (raw := GlobalConfig.load().proxy):
        return None
    if "://" not in raw:
        return {"server": raw}
    p = urlsplit(raw)
    if not (sc := p.scheme.lower()) or not (host := p.hostname):
        raise ValueError("Invalid proxy URL configuration")
    hd = f"[{host}]" if ":" in host else host
    has_auth = p.username is not None or p.password is not None
    port = p.port or ({"http": 80, "https": 443}.get(sc, 1080) if has_auth else None)
    cfg: pw_api.ProxySettings = {"server": f"{sc}://{hd}" + (f":{port}" if port is not None else "")}
    if p.username is not None:
        cfg["username"] = unquote(p.username)
    if p.password is not None:
        cfg["password"] = unquote(p.password)
    return cfg


async def _get_browser_type() -> tuple[pw_api.BrowserType, str, str | None]:
    n = GlobalConfig.load().browser
    name, ch = ("chromium", n) if n in ("chrome", "msedge") else (n, None)
    return getattr(await _ensure_playwright(), name), name, ch


@asynccontextmanager
async def _session(caller: str) -> AsyncGenerator[tuple[pw_api.BrowserType, str, str | None, str]]:
    st = _get_state()
    if not (ctx := _playwright_context.get()) or ctx[0] is not st:
        raise RuntimeError(f"{caller}() must be called inside create_playwright_context()")
    bt, name, ch = await _get_browser_type()
    st.in_use += 1
    try:
        yield bt, name, ch, f"{name} ({ch})" if ch else name
    finally:
        st.in_use -= 1
        st.last_use_ended = time.monotonic()
        if st.in_use == 0:
            st.idle_event.set()


@asynccontextmanager
async def get_browser(*, headless: bool = False) -> AsyncGenerator[pw_api.Browser]:
    async with _session("get_browser") as (bt, _, ch, disp):
        logger.opt(colors=True).debug(f"Launching browser <g>{disp}</> with <c>headless</>=<y>{headless}</>")
        async with await bt.launch(channel=ch, headless=headless, proxy=proxy_settings()) as b:
            yield b


@asynccontextmanager
async def get_persistent_context(
    user_data_dir: Path, viewport: pw_api.ViewportSize | None = None, *, headless: bool = False
) -> AsyncGenerator[pw_api.BrowserContext]:
    async with _session("get_persistent_context") as (bt, name, ch, disp):
        d = user_data_dir / (f"{name}_{ch}" if ch else name)
        logger.opt(colors=True).debug(f"Launching persistent context <g>{disp}</> at <i><y>{escape_tag(str(d))}</></>")
        kw: dict[str, Any] = {"channel": ch, "headless": headless, "proxy": proxy_settings(), "viewport": viewport}
        async with await bt.launch_persistent_context(d, **kw, java_script_enabled=True) as ctx:
            yield ctx


async def shutdown_playwright() -> None:
    st = _get_state()
    async with st.instance_lock:
        pw, st.instance = st.instance, None
    if pw is not None:
        with suppress(Exception):
            await pw.stop()


@asynccontextmanager
async def create_playwright_context() -> AsyncGenerator[None]:
    st = _get_state()

    async def idle_loop(scope: anyio.CancelScope) -> None:
        with scope:
            while True:
                await st.idle_event.wait()
                st.idle_event.clear()
                if (rem := st.last_use_ended + PLAYWRIGHT_IDLE_TIMEOUT - time.monotonic()) > 0:
                    await asyncio.sleep(rem)
                if st.in_use == 0 and time.monotonic() >= st.last_use_ended + PLAYWRIGHT_IDLE_TIMEOUT and st.instance:
                    with anyio.CancelScope(shield=True):
                        await shutdown_playwright()

    async with st.context_lock:
        if st.context_users == 0:
            st.shutdown_loop_cancel_scope = sc = anyio.CancelScope()
            st.shutdown_loop_task = asyncio.create_task(idle_loop(sc))
        st.context_users += 1
    tok = _playwright_context.set(ctx := [st])
    try:
        yield
    finally:
        ctx.clear()
        _playwright_context.reset(tok)
        with anyio.CancelScope(shield=True):
            async with st.context_lock:
                st.context_users -= 1
                if st.context_users == 0:
                    task, scope = st.shutdown_loop_task, st.shutdown_loop_cancel_scope
                    st.shutdown_loop_task = st.shutdown_loop_cancel_scope = None
                    try:
                        if task and scope:
                            scope.cancel()
                            await task
                    finally:
                        await shutdown_playwright()


def pw_timeout_error() -> type[pw_api.TimeoutError]:
    return pw_api.TimeoutError
