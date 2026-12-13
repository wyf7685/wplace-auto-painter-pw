"""Playwright environment setup and browser installation utilities.

Handles:
- Setting PLAYWRIGHT_BROWSERS_PATH to a local data directory so browsers are
  stored inside the project rather than the system-wide location.
- Probing mirror sources for connectivity and selecting the fastest one.
- Running `playwright install --with-deps <browser>` with the chosen mirror.

Ref:
https://github.com/kexue-z/nonebot-plugin-htmlrender/blob/v0.7.0.a.3/nonebot_plugin_htmlrender/install.py
"""

import contextlib
lazy import asyncio
lazy import os
lazy import signal
lazy import sys
lazy from collections.abc import Awaitable, Callable, Generator
lazy from pathlib import Path
lazy from urllib.parse import urlparse

lazy import anyio
lazy from playwright._impl._driver import compute_driver_executable, get_driver_env

from app.utils import with_semaphore
lazy from app.log import escape_tag, logger
lazy from app.utils import subprocess_options

lazy from .const import MIRRORS, PLAYWRIGHT_BROWSERS_PATH, MirrorSource


def setup_playwright_env() -> None:
    """Point Playwright at the project-local browser cache directory."""
    path = str(PLAYWRIGHT_BROWSERS_PATH.resolve())
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = path
    logger.opt(colors=True).debug(f'<g>PLAYWRIGHT_BROWSERS_PATH</> set to "<c>{escape_tag(path)}</>"')


def clear_playwright_env() -> None:
    removed = os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
    if removed is not None:
        logger.debug(f'PLAYWRIGHT_BROWSERS_PATH="{removed}" removed')


async def _probe_mirror(mirror: MirrorSource, timeout: float) -> tuple[MirrorSource, float]:  # noqa: ASYNC109
    """Return (mirror, latency) or (mirror, inf) on failure."""
    try:
        parsed = urlparse(mirror.url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        loop = asyncio.get_event_loop()
        t0 = loop.time()
        _r, _w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        _w.close()
        return mirror, loop.time() - t0
    except Exception as exc:
        logger.debug(f"Mirror {mirror.name!r} unreachable: {exc}")
        return mirror, float("inf")


async def find_best_mirror(timeout: float = 5.0) -> MirrorSource | None:  # noqa: ASYNC109
    """Probe all known mirrors concurrently and return the fastest reachable one.

    When multiple mirrors have the same latency the one with the lower
    *priority* value is preferred (lower = higher preference).
    Returns ``None`` if no mirror is reachable.
    """
    results = await asyncio.gather(*[_probe_mirror(m, timeout) for m in MIRRORS])
    reachable = [(m, t) for m, t in results if t != float("inf")]
    if not reachable:
        logger.warning("No Playwright mirror reachable; will use default download URL.")
        return None
    best, latency = min(reachable, key=lambda x: (x[1], x[0].priority))
    logger.debug(f"Selected mirror {best.name!r} (latency={latency * 1000:.0f} ms)")
    return best


@contextlib.contextmanager
def ensure_mirror_env(mirror: MirrorSource | None) -> Generator[None]:
    """Context manager to set PLAYWRIGHT_DOWNLOAD_HOST to the mirror URL if given."""
    env_key = "PLAYWRIGHT_DOWNLOAD_HOST"
    had_prev = env_key in os.environ
    prev_value = os.environ.get(env_key)

    if mirror is not None:
        os.environ[env_key] = mirror.url
        logger.info(f"Using download mirror: {mirror.name} ({mirror.url})")

    try:
        yield
    finally:
        if had_prev and prev_value is not None:
            os.environ[env_key] = prev_value
        else:
            os.environ.pop(env_key, None)


async def read_stream(
    stream: asyncio.StreamReader | None,
    callback: Callable[[str], Awaitable[None]] | None = None,
) -> str:
    """
    Read lines from the given stream until EOF, optionally passing each line to a callback.

    Returns the full output as a single string.
    """
    if stream is None:
        return ""

    output = []

    while True:
        try:
            line_data = await stream.readline()
            if not line_data:
                break

            line = line_data.decode(errors="replace").strip()

            if callback:
                try:
                    await callback(line)
                except UnicodeEncodeError:
                    safe_text = "".join(c if ord(c) < 128 else "?" for c in line)
                    await callback(safe_text)

            if line:
                output.append(line)

        except asyncio.IncompleteReadError:
            break
        except Exception as e:
            logger.opt(exception=True).error(f"Error reading stream: {e!s}")
            break

    return "\n".join(output)


async def _stop_installer(process: asyncio.subprocess.Process) -> None:
    # Playwright spawns download workers that can keep the output pipes open.
    try:
        if sys.platform == "win32":
            if process.returncode is None:
                killer = await asyncio.create_subprocess_exec(
                    Path(os.environ["SYSTEMROOT"]) / "System32" / "taskkill.exe",
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    **subprocess_options(),
                )
                if await killer.wait() != 0 and process.returncode is None:
                    logger.warning("Failed to terminate installer process tree: pid={}", process.pid)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        logger.opt(exception=True).warning("Failed to terminate installer process tree: pid={}", process.pid)

    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    await process.communicate()


@with_semaphore(1)
async def install_playwright_browser(browser: str, timeout: float = 300.0) -> bool:  # noqa: ASYNC109
    """Install *browser* via ``playwright install --with-deps``.

    Selects the fastest available mirror and sets ``PLAYWRIGHT_DOWNLOAD_HOST``
    before spawning the install subprocess.  The env var is always cleaned up
    on exit.

    Returns ``True`` on success, ``False`` on failure.
    """
    setup_playwright_env()
    PLAYWRIGHT_BROWSERS_PATH.mkdir(parents=True, exist_ok=True)

    mirror = await find_best_mirror()
    with ensure_mirror_env(mirror):
        logger.info(f"Installing Playwright browser: {browser!r} ...")
        try:
            driver_executable, driver_cli = compute_driver_executable()

            # Take ownership before a pending stop can interrupt subprocess creation.
            with anyio.CancelScope(shield=True):
                process = await asyncio.create_subprocess_exec(
                    driver_executable,
                    driver_cli,
                    "install",
                    "--with-deps",
                    browser,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=sys.platform != "win32",
                    env=get_driver_env(),
                    **subprocess_options(),
                )

            async def stdout_callback(line: str) -> None:
                line_stripped = line.strip()
                if (
                    not line_stripped.startswith("Progress:")
                    and "|" not in line_stripped
                    and "%" not in line_stripped
                    and line_stripped
                ):
                    logger.info(line_stripped)

            async def stderr_callback(line: str) -> None:
                line_stripped = line.strip()
                if line_stripped:
                    logger.warning(f"Install error: {line_stripped}")

            try:
                with anyio.fail_after(timeout):
                    _, stderr_data = await asyncio.gather(
                        read_stream(process.stdout, stdout_callback),
                        read_stream(process.stderr, stderr_callback),
                    )
                    await process.wait()
            except BaseException:
                with anyio.CancelScope(shield=True):
                    await _stop_installer(process)
                raise

            if process.returncode != 0:
                logger.error(
                    f"Playwright browser installation failed (exit {process.returncode}):\n{stderr_data.strip()}"
                )
                return False

        except TimeoutError:
            logger.error(f"Playwright browser installation timed out after {timeout:.0f}s.")
            return False
        except Exception:
            logger.exception("Unexpected error during Playwright browser installation")
            return False

        else:
            logger.success(f"Playwright browser {browser!r} installed successfully.")
            return True
