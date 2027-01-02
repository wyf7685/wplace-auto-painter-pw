"""Install Playwright-managed browsers in the application cache."""

import codecs
import contextlib
import os
import re
import signal
import stat
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
lazy import asyncio
lazy import json

lazy import anyio
lazy from playwright._impl._driver import compute_driver_executable, get_driver_env

from app.utils import with_semaphore
lazy from app.exception import BrowserNotAvailable
lazy from app.log import escape_tag, logger
lazy from app.proxy import redact_url_credentials
lazy from app.utils import subprocess_options

lazy from .const import PLAYWRIGHT_BROWSERS_PATH, PLAYWRIGHT_DOWNLOAD_MIRROR


def setup_playwright_env() -> None:
    """Point Playwright at the project-local browser cache directory."""
    path = str(PLAYWRIGHT_BROWSERS_PATH.resolve())
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = path
    logger.opt(colors=True).debug(f'<g>PLAYWRIGHT_BROWSERS_PATH</> set to "<c>{escape_tag(path)}</>"')


def build_revision(name: str, build: str) -> int | None:
    match = re.fullmatch(rf"{name}-([1-9][0-9]*)", build)
    return int(match[1]) if match else None


def managed_build(name: str, executable: Path) -> tuple[Path, int]:
    root = PLAYWRIGHT_BROWSERS_PATH.resolve()
    try:
        parts = executable.relative_to(root).parts
    except ValueError as exc:
        raise BrowserNotAvailable(f"Browser executable outside Playwright cache: {executable}") from exc
    if len(parts) < 2 or ".." in parts or (revision := build_revision(name, parts[0])) is None:
        raise BrowserNotAvailable(f"Unknown Playwright browser build: {executable}")
    return root / parts[0], revision


def check_installation(name: str, executable: str) -> str | None:
    """Return what needs installing, invalidating only a stale completion marker."""
    path = Path(executable)
    try:
        build, _ = managed_build(name, path)
        if build.is_symlink() or build.is_junction():
            raise BrowserNotAvailable(f"Unsafe browser installation directory: {build}")
        marker = build / "INSTALLATION_COMPLETE"
        try:
            marker_info = marker.lstat()
        except FileNotFoundError:
            return f"Missing installation marker: {marker}"
        if not stat.S_ISREG(marker_info.st_mode):
            raise BrowserNotAvailable(f"Invalid browser installation marker: {marker}")
        try:
            executable_info = path.stat()
        except FileNotFoundError:
            # The CLI skips marked builds. --force would also replace shared tools.
            marker.unlink(missing_ok=True)
            return f"Missing browser executable: {path}"
        if not stat.S_ISREG(executable_info.st_mode):
            raise BrowserNotAvailable(f"Invalid browser executable: {path}")
    except OSError as exc:
        raise BrowserNotAvailable(f"Cannot check {name} installation: {exc}") from exc
    return None


def _check_winldd(driver_cli: str) -> None:
    # Firefox and WebKit validate DLLs with this shared tool. Never take a deletion path from a launch error.
    registry = json.loads(Path(driver_cli).with_name("browsers.json").read_bytes())
    revision = next(item["revision"] for item in registry["browsers"] if item["name"] == "winldd")
    executable = PLAYWRIGHT_BROWSERS_PATH.resolve() / f"winldd-{revision}" / "PrintDeps.exe"
    if missing := check_installation("winldd", str(executable)):
        logger.warning(missing)


def _has_custom_host(browser: str) -> bool:
    # Read the original environment for case-insensitive lookup on Windows.
    return any(
        os.environ.get(key)
        or os.environ.get(f"npm_config_{key.lower()}")
        or os.environ.get(f"npm_package_config_{key.lower()}")
        for key in ("PLAYWRIGHT_DOWNLOAD_HOST", f"PLAYWRIGHT_{browser.upper()}_DOWNLOAD_HOST")
    )


async def read_stream(stream: asyncio.StreamReader, callback: Callable[[str], Awaitable[None]]) -> None:
    """Read progress lines without retaining installer output or exceeding readline's size limit."""
    pending = ""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    previous_cr = False

    async def emit(raw_line: str) -> None:
        line = raw_line.strip()
        if line:
            try:
                await callback(line)
            except UnicodeEncodeError:
                await callback("".join(c if ord(c) < 128 else "?" for c in line))

    while True:
        try:
            chunk = await stream.read(4096)
            decoded = decoder.decode(chunk, final=not chunk)
            if previous_cr and decoded.startswith("\n"):
                decoded = decoded[1:]
            previous_cr = decoded.endswith("\r")
            lines = decoded.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            pending += lines[0]
            for line in lines[1:]:
                await emit(pending)
                pending = line
            if len(pending) >= 65536:
                await emit(pending)
                pending = ""
            if not chunk:
                break
        except Exception as exc:
            logger.exception(f"Error reading stream: {exc!s}")
            break

    if pending:
        await emit(pending)


async def _stop_installer(process: asyncio.subprocess.Process) -> None:
    # Playwright spawns download workers that can keep the output pipes open.
    try:
        if sys.platform == "win32":
            if process.returncode is None:
                system_root = Path(os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows")
                killer = await asyncio.create_subprocess_exec(
                    system_root / "System32" / "taskkill.exe",
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                    stdin=asyncio.subprocess.DEVNULL,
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


# The CLI wraps network, extraction and filesystem failures in the same final error.
# Only a download worker's transport diagnostic justifies switching hosts.
_NETWORK_ERROR = re.compile(
    r"Download failed: (?:server returned code \d+|size mismatch|server closed connection)|"
    r"\b(?:ENOTFOUND|EAI_AGAIN|ECONNRESET|ECONNREFUSED|ETIMEDOUT|ENETUNREACH|EHOSTUNREACH)\b|"
    r"timed out after \d+ms"
)
_URL_SUFFIX = re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s?#]*)[?#]\S*")


def _installer_message(line: str) -> str:
    if "://" not in line:
        return line
    return redact_url_credentials(_URL_SUFFIX.sub(r"\1", line))


async def _run_installer(command: tuple[str, ...], env: dict[str, str]) -> tuple[int, bool]:
    # Take ownership before a pending stop can interrupt subprocess creation.
    with anyio.CancelScope(shield=True):
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=sys.platform != "win32",
            env=env,
            **subprocess_options(),
        )

    download_failed = network_error = in_response_body = False

    async def stdout_callback(line: str) -> None:
        nonlocal download_failed
        if line.startswith("Error: Failed to download "):
            download_failed = True
        if line.startswith("|"):
            line = line.rpartition("|")[2].strip()
        logger.info(_installer_message(line))

    async def stderr_callback(line: str) -> None:
        nonlocal network_error, in_response_body
        # The download worker embeds an untrusted, possibly multiline body before the URL.
        if in_response_body:
            _, end, url = line.rpartition("'. URL: ")
            if not end:
                return
            in_response_body = False
            line = f"URL: {url}"
        elif line.startswith("Error: Download failed: server returned code "):
            line, marker, body = line.partition(" body '")
            if marker:
                _, end, url = body.rpartition("'. URL: ")
                in_response_body = not end
                if end:
                    line += f". URL: {url}"
        if line.startswith("Error:"):
            network_error = _NETWORK_ERROR.search(line) is not None
        logger.warning(_installer_message(line))

    try:
        assert process.stdout is not None
        assert process.stderr is not None
        await asyncio.gather(read_stream(process.stdout, stdout_callback), read_stream(process.stderr, stderr_callback))
        return await process.wait(), download_failed and network_error
    except BaseException:
        with anyio.CancelScope(shield=True):
            await _stop_installer(process)
        raise


def dependency_install_command(browser: str) -> tuple[str, ...]:
    return (*compute_driver_executable(), "install-deps", browser)


async def _install_browser_files(browser: str, env: dict[str, str]) -> int:
    driver, cli = compute_driver_executable()
    if sys.platform == "win32" and browser in {"firefox", "webkit"}:
        await anyio.to_thread.run_sync(_check_winldd, cli)
    # Linux --with-deps runs apt even when all libraries are present. Probe the downloaded build first.
    command = (driver, cli, "install", "--no-remove")
    if browser == "chromium":
        command += ("--no-shell",)
    primary = (*command, "--with-deps", browser) if sys.platform == "win32" else (*command, browser)
    code, download_failed = await _run_installer(primary, env)
    if code and download_failed and not _has_custom_host(browser):
        logger.warning("Playwright download failed; retrying via npmmirror.")
        env["PLAYWRIGHT_DOWNLOAD_HOST"] = PLAYWRIGHT_DOWNLOAD_MIRROR
        code, _ = await _run_installer((*command, browser), env)
    return code


@with_semaphore(1)
async def install_playwright_browser(
    browser: str,
    timeout: float = 900.0,  # noqa: ASYNC109
    *,
    dependencies_only: bool = False,
) -> bool:
    """Install a browser or its system dependencies, keeping download retries within one deadline."""
    setup_playwright_env()
    target = f"system dependencies for {browser!r}" if dependencies_only else f"browser {browser!r}"
    logger.info(f"Installing Playwright {target} ...")
    try:
        env = get_driver_env()
        with anyio.fail_after(timeout):
            if dependencies_only:
                code, _ = await _run_installer(dependency_install_command(browser), env)
            else:
                PLAYWRIGHT_BROWSERS_PATH.mkdir(parents=True, exist_ok=True)
                code = await _install_browser_files(browser, env)
    except TimeoutError:
        logger.error(f"Playwright {target} installation timed out after {timeout:.0f}s.")
        return False
    except Exception:
        logger.exception(f"Unexpected error installing Playwright {target}")
        return False
    if code:
        logger.error(f"Playwright {target} installation failed (exit {code}).")
        return False
    logger.success(f"Playwright {target} installed successfully.")
    return True
