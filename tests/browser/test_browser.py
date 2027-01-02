import asyncio
import logging
import os
import shlex
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
lazy from playwright.async_api import BrowserType, Error, Playwright

import app.browser.install as install
import app.browser.manager as manager
from app.exception import BrowserNotAvailable
from app.proxy import proxy_url


class FakePlaywright:
    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        await anyio.lowlevel.checkpoint()
        self.stopped = True


@pytest.fixture
def playwright_state(monkeypatch: pytest.MonkeyPatch) -> manager._PlaywrightState:
    state = manager._PlaywrightState()
    monkeypatch.setattr(manager, "_get_state", lambda: state)
    monkeypatch.setattr(manager, "logger", logging.getLogger(__name__))
    return state


@pytest.fixture
def forbid_browser_start(monkeypatch: pytest.MonkeyPatch) -> None:
    async def initialize() -> tuple[BrowserType, str, str | None]:
        pytest.fail("Browser initialization must not run without a lifecycle context")

    monkeypatch.setattr(manager, "_get_browser_type", initialize)


def test_playwright_context_finishes_cleanup_when_cancelled(playwright_state: manager._PlaywrightState) -> None:
    playwright = FakePlaywright()
    playwright_state.instance = cast("Playwright", playwright)

    async def run() -> None:
        with anyio.CancelScope() as cancel_scope:
            async with manager.create_playwright_context():
                await anyio.lowlevel.checkpoint()
                cancel_scope.cancel()
                await anyio.sleep_forever()

        assert cancel_scope.cancelled_caught
        assert playwright.stopped
        assert playwright_state.instance is None

    anyio.run(run)


def test_playwright_context_waits_for_in_progress_idle_shutdown(
    monkeypatch: pytest.MonkeyPatch,
    playwright_state: manager._PlaywrightState,
) -> None:
    monkeypatch.setattr(manager, "PLAYWRIGHT_IDLE_TIMEOUT", 0)

    async def run() -> None:
        stop_started = anyio.Event()
        release_stop = anyio.Event()
        lifecycle_exited = anyio.Event()

        class DelayedPlaywright(FakePlaywright):
            async def stop(self) -> None:
                stop_started.set()
                await release_stop.wait()
                await super().stop()

        playwright = DelayedPlaywright()
        playwright_state.instance = cast("Playwright", playwright)

        async def owner() -> None:
            async with manager.create_playwright_context():
                playwright_state.idle_event.set()
                await stop_started.wait()
            assert playwright.stopped
            lifecycle_exited.set()

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(owner)
            await stop_started.wait()
            await anyio.lowlevel.checkpoint()
            assert not lifecycle_exited.is_set()
            release_stop.set()

        assert lifecycle_exited.is_set()
        assert playwright_state.instance is None

    anyio.run(run)


def test_last_tab_close_does_not_replace_inflight_failure(
    playwright_state: manager._PlaywrightState, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    context = SimpleNamespace(close=AsyncMock(side_effect=manager.TargetClosedError()))
    browser = SimpleNamespace(
        executable_path=str(tmp_path / "chromium-42" / "chrome"),
        launch_persistent_context=AsyncMock(return_value=context),
    )
    monkeypatch.setattr(install, "PLAYWRIGHT_BROWSERS_PATH", tmp_path)
    monkeypatch.setattr(manager, "_get_browser_type", AsyncMock(return_value=(browser, "chromium", None)))
    monkeypatch.setattr(manager, "proxy_settings", lambda: None)
    monkeypatch.setattr(manager, "logger", Mock())

    async def run() -> None:
        async with manager.create_playwright_context():
            with pytest.raises(RuntimeError, match="result unknown"):
                async with manager.get_persistent_context(tmp_path / "account"):
                    raise RuntimeError("result unknown")
            context.close.assert_awaited_once()
            assert playwright_state.in_use == 0

    anyio.run(run)


@pytest.mark.usefixtures("forbid_browser_start")
@pytest.mark.parametrize("persistent", [False, True])
def test_browser_acquisition_requires_lifecycle_context(persistent: bool) -> None:
    async def run() -> None:
        context = manager.get_persistent_context(Path("profile")) if persistent else manager.get_browser()
        with pytest.raises(RuntimeError):
            async with context:
                pytest.fail("Browser acquisition must reject a missing lifecycle context")

    anyio.run(run)


@pytest.mark.usefixtures("playwright_state", "forbid_browser_start")
def test_browser_rejects_task_outside_active_lifecycle_context() -> None:
    async def run() -> None:
        owner_ready = anyio.Event()
        checked = anyio.Event()

        async def unrelated_task() -> None:
            await owner_ready.wait()
            with pytest.raises(RuntimeError):
                async with manager.get_browser():
                    pytest.fail("Another task's lifecycle context must not authorize browser acquisition")
            checked.set()

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(unrelated_task)
            async with manager.create_playwright_context():
                owner_ready.set()
                await checked.wait()

    anyio.run(run)


@pytest.mark.usefixtures("playwright_state", "forbid_browser_start")
def test_browser_rejects_inherited_context_after_owner_exits() -> None:
    async def run() -> None:
        owner_exited = anyio.Event()

        async def child_task() -> None:
            await owner_exited.wait()
            with pytest.raises(RuntimeError):
                async with manager.get_browser():
                    pytest.fail("An expired lifecycle context must not authorize browser acquisition")

        async with anyio.create_task_group() as task_group:
            async with manager.create_playwright_context():
                task_group.start_soon(child_task)
            owner_exited.set()

    anyio.run(run)


def test_nested_playwright_context_stops_only_after_outer_exit(playwright_state: manager._PlaywrightState) -> None:
    playwright = FakePlaywright()
    playwright_state.instance = cast("Playwright", playwright)

    async def run() -> None:
        async with manager.create_playwright_context():
            async with manager.create_playwright_context():
                await anyio.lowlevel.checkpoint()
            assert not playwright.stopped
        assert playwright.stopped

    anyio.run(run)


def test_concurrent_playwright_context_keeps_remaining_owner_alive(playwright_state: manager._PlaywrightState) -> None:
    playwright = FakePlaywright()
    playwright_state.instance = cast("Playwright", playwright)

    async def run() -> None:
        owner_ready = anyio.Event()
        release_owner = anyio.Event()
        owner_exited = anyio.Event()

        async def other_owner() -> None:
            async with manager.create_playwright_context():
                owner_ready.set()
                await release_owner.wait()
            owner_exited.set()

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(other_owner)
            await owner_ready.wait()
            async with manager.create_playwright_context():
                release_owner.set()
                await owner_exited.wait()
                assert not playwright.stopped
        assert playwright.stopped

    anyio.run(run)


def test_system_channels_are_probed_without_installing_chromium(
    monkeypatch: pytest.MonkeyPatch, playwright_state: manager._PlaywrightState
) -> None:
    config = manager.GlobalConfig(browser=manager.ConfigBrowserType.CHROME)
    monkeypatch.setattr(manager.GlobalConfig, "load", lambda: config)
    install_browser = AsyncMock()
    monkeypatch.setattr(manager, "install_playwright_browser", install_browser)
    probe = AsyncMock()
    launch = AsyncMock(return_value=probe)
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
    playwright_state.instance = cast("Playwright", driver)

    async def run() -> None:
        await manager._get_browser_type()
        launch.assert_awaited_once_with(channel="chrome", headless=True)
        probe.close.assert_awaited_once()
        config.browser = manager.ConfigBrowserType.MSEDGE
        launch.side_effect = Error("Executable doesn't exist at system path")
        with pytest.raises(BrowserNotAvailable, match="msedge"):
            await manager._get_browser_type()
        launch.assert_awaited_with(channel="msedge", headless=True)
        install_browser.assert_not_awaited()

    anyio.run(run)


@pytest.mark.parametrize("name", ["chromium", "firefox", "webkit"])
@pytest.mark.parametrize("missing", ["both", "marker", "executable", "still-missing"])
def test_managed_browser_repairs_only_incomplete_build(
    monkeypatch: pytest.MonkeyPatch, playwright_state: manager._PlaywrightState, tmp_path: Path, name: str, missing: str
) -> None:
    config = manager.GlobalConfig(browser=manager.ConfigBrowserType(name))
    monkeypatch.setattr(manager.GlobalConfig, "load", lambda: config)
    monkeypatch.setattr(install, "PLAYWRIGHT_BROWSERS_PATH", tmp_path)
    build = tmp_path / f"{name}-42"
    marker = build / "INSTALLATION_COMPLETE"
    executable = build / "bin" / "browser"
    previous = tmp_path / f"{name}-41" / marker.name
    previous.parent.mkdir()
    previous.touch()
    if missing == "marker":
        executable.parent.mkdir(parents=True)
        executable.touch()
    elif missing == "executable":
        build.mkdir()
        marker.touch()
    probe = AsyncMock()
    launch = AsyncMock(return_value=probe)
    browser_type = SimpleNamespace(executable_path=str(executable), launch=launch)
    playwright_state.instance = cast("Playwright", SimpleNamespace(**{name: browser_type}))
    installed: list[str] = []

    async def install_browser(browser: str) -> bool:
        installed.append(browser)
        launch.assert_not_awaited()
        assert not await anyio.Path(marker).exists()
        await anyio.Path(executable.parent).mkdir(parents=True, exist_ok=True)
        await anyio.Path(executable).touch()
        if missing != "still-missing":
            await anyio.Path(marker).touch()
        return True

    monkeypatch.setattr(manager, "install_playwright_browser", install_browser)

    async def run() -> None:
        if missing == "still-missing":
            with pytest.raises(BrowserNotAvailable, match="still unavailable"):
                await manager._get_browser_type()
            launch.assert_not_awaited()
        else:
            async with anyio.create_task_group() as group:
                group.start_soon(manager._get_browser_type)
                group.start_soon(manager._get_browser_type)
            launch.assert_awaited_once_with(channel="chromium" if name == "chromium" else None, headless=True)
            probe.close.assert_awaited_once()

    anyio.run(run)
    assert installed == [name]
    assert previous.is_file()


@pytest.mark.parametrize("folder", ["../chromium-42", "firefox-42", "chromium-42/../chromium-41"])
def test_invalid_browser_path_cannot_invalidate_other_installations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    cache = tmp_path / "browsers"
    monkeypatch.setattr(install, "PLAYWRIGHT_BROWSERS_PATH", cache)
    (cache / "chromium-42").mkdir(parents=True)
    marker = cache / folder / "INSTALLATION_COMPLETE"
    marker.parent.mkdir(exist_ok=True)
    marker.touch()
    with pytest.raises(BrowserNotAvailable):
        install.check_installation("chromium", str(marker.parent / "missing"))
    assert marker.is_file()


_MISSING_LIBRARY = (
    "BrowserType.launch: Target page, context or browser has been closed\nBrowser logs:\n"
    "[pid=1234][err] chrome: error while loading shared libraries: libnss3.so: "
    "cannot open shared object file: No such file or directory"
)


@pytest.mark.parametrize(
    ("platform", "message", "repair"),
    [
        ("win32", "Host system is missing dependencies to run browsers.", "browser"),
        ("linux", "Executable doesn't exist at /tmp/chrome", "browser"),
        ("linux", "Host system is missing dependencies to run browsers.", "dependencies"),
        ("linux", _MISSING_LIBRARY, "dependencies"),
        ("linux", _MISSING_LIBRARY.replace("libnss3.so", "libX11.so.6"), "dependencies"),
        ("win32", _MISSING_LIBRARY, None),
        ("linux", _MISSING_LIBRARY.replace("No such file or directory", "Permission denied"), None),
        ("linux", "libc.so.6: version `GLIBC_2.38' not found", None),
        ("linux", "symbol lookup error: undefined symbol", None),
        ("linux", "Missing X server or $DISPLAY", None),
        ("linux", "No usable sandbox!", None),
        ("linux", "Browser process crashed", None),
    ],
)
def test_only_installable_launch_errors_trigger_repair(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str, message: str, repair: str | None
) -> None:
    monkeypatch.setattr(manager, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(install, "PLAYWRIGHT_BROWSERS_PATH", tmp_path)
    build = tmp_path / "chromium-42"
    build.mkdir()
    marker = build / "INSTALLATION_COMPLETE"
    marker.touch()
    executable = build / "chrome"
    executable.touch()
    probe = AsyncMock()
    launch = AsyncMock(side_effect=[Error(message), probe])
    browser_type = cast("BrowserType", SimpleNamespace(executable_path=str(executable), launch=launch))
    installer = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "install_playwright_browser", installer)
    if repair:
        anyio.run(manager._ensure_browser, browser_type, "chromium", None)
        if repair == "dependencies":
            installer.assert_awaited_once_with("chromium", dependencies_only=True)
        else:
            installer.assert_awaited_once_with("chromium")
        probe.close.assert_awaited_once()
    else:
        with pytest.raises(BrowserNotAvailable) as error:
            anyio.run(manager._ensure_browser, browser_type, "chromium", None)
        assert message in str(error.value)
        installer.assert_not_awaited()
    assert marker.is_file()


@pytest.mark.parametrize("outcome", ["ready", "repaired", "denied", "still-missing"])
def test_linux_download_precedes_optional_dependency_repair(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
    monkeypatch.setattr(manager, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(install, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(install, "PLAYWRIGHT_BROWSERS_PATH", tmp_path)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    driver = ("/opt/My App/node", "/opt/My App/driver's package/cli.js")
    monkeypatch.setattr(install, "compute_driver_executable", lambda: driver)
    executable = tmp_path / "chromium-42" / "chrome"
    commands: list[tuple[str, ...]] = []

    async def run_installer(command: tuple[str, ...], _env: dict[str, str]) -> tuple[int, bool]:
        commands.append(command[2:])
        if command[2] == "install-deps":
            return (1 if outcome == "denied" else 0), False
        await anyio.Path(executable.parent).mkdir()
        await anyio.Path(executable).touch()
        await anyio.Path(executable.parent / "INSTALLATION_COMPLETE").touch()
        return 0, False

    monkeypatch.setattr(install, "_run_installer", run_installer)
    probe = AsyncMock()
    launch = AsyncMock(return_value=probe)
    if outcome != "ready":
        launch.side_effect = [Error(_MISSING_LIBRARY), Error(_MISSING_LIBRARY) if outcome == "still-missing" else probe]
    browser = cast("BrowserType", SimpleNamespace(executable_path=str(executable), launch=launch))
    if outcome in {"denied", "still-missing"}:
        with pytest.raises(BrowserNotAvailable, match=r"libnss3\.so") as error:
            anyio.run(manager._ensure_browser, browser, "chromium", None)
        assert shlex.split(str(error.value).splitlines()[-1]) == [*driver, "install-deps", "chromium"]
    else:
        anyio.run(manager._ensure_browser, browser, "chromium", None)
        probe.close.assert_awaited_once()
    assert set(commands[0]) == {"install", "--no-remove", "--no-shell", "chromium"}
    assert commands[1:] == ([] if outcome == "ready" else [("install-deps", "chromium")])


@pytest.mark.parametrize("name", ["firefox", "webkit"])
def test_windows_repairs_only_the_bundled_winldd_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    monkeypatch.setattr(install, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(install, "PLAYWRIGHT_BROWSERS_PATH", tmp_path)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setattr(install, "compute_driver_executable", lambda: ("node", str(tmp_path / "cli.js")))
    (tmp_path / "browsers.json").write_text('{"browsers":[{"name":"winldd","revision":"77"}]}')
    executable = tmp_path / f"{name}-42" / "browser.exe"
    helper = tmp_path / "winldd-77" / "PrintDeps.exe"
    old = tmp_path / "winldd-76"
    for directory in (executable.parent, helper.parent, old):
        directory.mkdir()
        (directory / "INSTALLATION_COMPLETE").touch()
    executable.touch()
    probe = AsyncMock()

    async def launch(**_options: object) -> AsyncMock:
        if not await anyio.Path(helper).is_file():
            raise Error(f"Executable doesn't exist at {helper}")
        return probe

    async def run_installer(command: tuple[str, ...], _env: dict[str, str]) -> tuple[int, bool]:
        assert command[-1] == name
        assert "--force" not in command
        marker = anyio.Path(helper.parent / "INSTALLATION_COMPLETE")
        if not await marker.exists():
            await anyio.Path(helper).touch()
            await marker.touch()
        return 0, False

    monkeypatch.setattr(install, "_run_installer", run_installer)
    browser = cast("BrowserType", SimpleNamespace(executable_path=str(executable), launch=launch))
    anyio.run(manager._ensure_browser, browser, name, None)
    probe.close.assert_awaited_once()
    assert (old / "INSTALLATION_COMPLETE").is_file()
    assert (executable.parent / "INSTALLATION_COMPLETE").is_file()


def test_full_chromium_headless_keeps_managed_profile(
    monkeypatch: pytest.MonkeyPatch, playwright_state: manager._PlaywrightState, tmp_path: Path
) -> None:
    monkeypatch.setattr(manager.GlobalConfig, "load", manager.GlobalConfig)
    monkeypatch.setattr(manager, "logger", install.logger)
    monkeypatch.setattr(install, "PLAYWRIGHT_BROWSERS_PATH", tmp_path)
    build = tmp_path / "chromium-42"
    build.mkdir()
    (build / "INSTALLATION_COMPLETE").touch()
    executable = build / "chrome"
    executable.touch()
    launch = AsyncMock()
    persistent = AsyncMock()
    chromium = SimpleNamespace(executable_path=str(executable), launch=launch, launch_persistent_context=persistent)
    playwright_state.instance = cast("Playwright", SimpleNamespace(chromium=chromium, stop=AsyncMock()))
    account = tmp_path / "account"

    async def run() -> None:
        async with manager.create_playwright_context():
            async with manager.get_browser(headless=True):
                launch.assert_awaited_with(channel="chromium", headless=True, proxy=None)
            for headless in (True, False):
                async with manager.get_persistent_context(account, headless=headless):
                    options = persistent.await_args_list[-1].kwargs
                    assert options["user_data_dir"] == account / "chromium-42"
                    assert options["channel"] == ("chromium" if headless else None)

    anyio.run(run)


@pytest.mark.parametrize("stage", ["spawn", "handshake"])
def test_driver_failure_stops_all_accounts_until_next_run(
    monkeypatch: pytest.MonkeyPatch, playwright_state: manager._PlaywrightState, stage: str
) -> None:
    monkeypatch.setattr(manager.GlobalConfig, "load", manager.GlobalConfig)
    monkeypatch.setattr(manager, "setup_playwright_env", lambda: None)
    driver = SimpleNamespace(chromium=object(), stop=AsyncMock())
    failure = Error("Cannot launch Node.js") if stage == "spawn" else Exception("Connection closed during handshake")
    start = AsyncMock(side_effect=[failure, driver])
    monkeypatch.setattr(manager, "async_playwright", lambda: SimpleNamespace(start=start))
    monkeypatch.setattr(manager, "_probe_browser", AsyncMock(return_value=None))

    async def run() -> None:
        async with manager.create_playwright_context():
            for _ in range(2):
                with pytest.raises(BrowserNotAvailable, match="Cannot start Playwright driver") as error:
                    await manager._get_browser_type()
                assert str(failure) in str(error.value)
            start.assert_awaited_once()
            assert playwright_state.instance is None
        async with manager.create_playwright_context():
            assert (await manager._get_browser_type())[0] is driver.chromium

    anyio.run(run)


def test_cancelled_driver_start_can_retry_in_same_run(
    monkeypatch: pytest.MonkeyPatch, playwright_state: manager._PlaywrightState
) -> None:
    monkeypatch.setattr(manager.GlobalConfig, "load", manager.GlobalConfig)
    monkeypatch.setattr(manager, "setup_playwright_env", lambda: None)
    driver = SimpleNamespace(chromium=object(), stop=AsyncMock())
    start = AsyncMock(side_effect=[asyncio.CancelledError(), driver])
    monkeypatch.setattr(manager, "async_playwright", lambda: SimpleNamespace(start=start))
    monkeypatch.setattr(manager, "_probe_browser", AsyncMock(return_value=None))

    async def run() -> None:
        async with manager.create_playwright_context():
            with pytest.raises(asyncio.CancelledError):
                await manager._get_browser_type()
            assert (await manager._get_browser_type())[0] is driver.chromium
        assert playwright_state.instance is None

    anyio.run(run)


@pytest.mark.parametrize("installed", [False, True])
def test_browser_failure_is_shared_until_last_owner_exits(
    monkeypatch: pytest.MonkeyPatch, playwright_state: manager._PlaywrightState, installed: bool
) -> None:
    monkeypatch.setattr(manager.GlobalConfig, "load", manager.GlobalConfig)
    driver = SimpleNamespace(chromium=object(), stop=AsyncMock())
    playwright_state.instance = cast("Playwright", driver)
    start = AsyncMock(return_value=driver)
    monkeypatch.setattr(manager, "async_playwright", lambda: SimpleNamespace(start=start))
    monkeypatch.setattr(manager, "setup_playwright_env", lambda: None)
    probe = AsyncMock(return_value=manager._InstallRequired("missing executable"))
    monkeypatch.setattr(manager, "_probe_browser", probe)

    async def run() -> None:
        started = anyio.Event()
        release = anyio.Event()
        failures: list[BrowserNotAvailable] = []

        async def install_browser(_name: str) -> bool:
            started.set()
            await release.wait()
            return installed

        installer = AsyncMock(side_effect=install_browser)
        monkeypatch.setattr(manager, "install_playwright_browser", installer)

        async def acquire() -> None:
            with pytest.raises(BrowserNotAvailable) as error:
                await manager._get_browser_type()
            failures.append(error.value)

        with anyio.fail_after(5):
            async with manager.create_playwright_context():
                async with manager.create_playwright_context(), anyio.create_task_group() as group:
                    group.start_soon(acquire)
                    await started.wait()
                    group.start_soon(acquire)
                    release.set()
                await manager.shutdown_playwright()
                await acquire()
                start.assert_not_awaited()
                installer.assert_awaited_once_with("chromium")
                assert probe.await_count == (2 if installed else 1)
                assert len({id(exc) for exc in failures}) == 3
                assert len({str(exc) for exc in failures}) == 1
            probe.return_value = None
            async with manager.create_playwright_context():
                assert (await manager._get_browser_type())[0] is driver.chromium

    anyio.run(run)


@pytest.mark.parametrize("cancel", [True, False])
def test_browser_preparation_can_resume_after_cancel_or_channel_change(
    monkeypatch: pytest.MonkeyPatch, playwright_state: manager._PlaywrightState, cancel: bool
) -> None:
    config = manager.GlobalConfig()
    monkeypatch.setattr(manager.GlobalConfig, "load", lambda: config)
    driver = SimpleNamespace(chromium=object(), stop=AsyncMock())
    playwright_state.instance = cast("Playwright", driver)
    probe = AsyncMock(side_effect=[manager._InstallRequired("missing"), None])
    monkeypatch.setattr(manager, "_probe_browser", probe)

    async def run() -> None:
        async def install_browser(_name: str) -> bool:
            if cancel:
                scope.cancel()
                await anyio.lowlevel.checkpoint()
            return False

        monkeypatch.setattr(manager, "install_playwright_browser", install_browser)
        async with manager.create_playwright_context():
            with anyio.CancelScope() as scope:
                if cancel:
                    await manager._get_browser_type()
                else:
                    with pytest.raises(BrowserNotAvailable):
                        await manager._get_browser_type()
                    config.browser = manager.ConfigBrowserType.CHROME
            assert scope.cancelled_caught is cancel
            assert (await manager._get_browser_type())[2] == (None if cancel else "chrome")

    anyio.run(run)


@pytest.mark.parametrize(
    ("browser", "failure", "override", "fallback"),
    [
        ("chromium", "http", None, True),
        ("firefox", "http", None, True),
        ("webkit", "http", None, True),
        ("chromium", "multiline", None, True),
        ("chromium", "dns", None, True),
        ("chromium", "disk", None, False),
        ("chromium", "deps", None, False),
        ("chromium", "http", "PLAYWRIGHT_DOWNLOAD_HOST", False),
        ("chromium", "http", "PLAYWRIGHT_CHROMIUM_DOWNLOAD_HOST", False),
        ("chromium", "http", "npm_config_playwright_download_host", False),
    ],
)
def test_install_fallback_only_for_default_download_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, browser: str, failure: str, override: str | None, fallback: bool
) -> None:
    driver = tmp_path / "installer.py"
    driver.write_text(
        """import os, sys
from pathlib import Path

host = os.environ.get('PLAYWRIGHT_DOWNLOAD_HOST', 'default')
with Path(__file__).with_suffix('.log').open('a') as log:
    print(host, *sys.argv[1:], file=log)
if host.startswith('https://registry.npmmirror.com/'):
    sys.exit(0)
failure = os.environ['TEST_INSTALL_FAILURE']
print('Downloading Chrome from https://example.invalid/browser.zip?secret')
print('Using proxy http://alice:secret@proxy.invalid:8080/path for downloads')
print('Dependency warning: library not found', file=sys.stderr)
print('|          |  10% of 300 MiB')
if failure == 'http':
    print("Error: Download failed: server returned code 404 body 'secret'. URL: https://test/", file=sys.stderr)
elif failure == 'multiline':
    print("Error: Download failed: server returned code 503 body 'secret", file=sys.stderr)
    print('Error: secret', file=sys.stderr)
    print("secret'. URL: https://test/browser.zip?secret", file=sys.stderr)
    print('    at download (worker.js:42)', file=sys.stderr)
elif failure == 'disk':
    print('Error: ENOSPC: no space left on device', file=sys.stderr)
else:
    print('Error: getaddrinfo ENOTFOUND example.invalid', file=sys.stderr)
if failure != 'deps':
    print('Error: Failed to download Chrome, caused by')
sys.exit(1)
"""
    )
    (tmp_path / "browsers.json").write_text('{"browsers":[{"name":"winldd","revision":"77"}]}')
    for key in ("PLAYWRIGHT_DOWNLOAD_HOST", f"PLAYWRIGHT_{browser.upper()}_DOWNLOAD_HOST"):
        monkeypatch.delenv(key, raising=False)
        for prefix in ("npm_config_", "npm_package_config_"):
            monkeypatch.delenv(prefix + key.lower(), raising=False)
    if override:
        monkeypatch.setenv(override, "https://custom.invalid")
    monkeypatch.setenv("TEST_INSTALL_FAILURE", failure)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setattr(install, "PLAYWRIGHT_BROWSERS_PATH", tmp_path)
    monkeypatch.setattr(install, "compute_driver_executable", lambda: (sys.executable, str(driver)))
    messages: list[str] = []
    monkeypatch.setattr(install.logger, "info", messages.append)
    monkeypatch.setattr(install.logger, "warning", messages.append)
    primary = os.environ.get("PLAYWRIGHT_DOWNLOAD_HOST", "default")
    assert anyio.run(install.install_playwright_browser, browser) is fallback
    assert os.environ.get("PLAYWRIGHT_DOWNLOAD_HOST", "default") == primary
    attempts = driver.with_suffix(".log").read_text().splitlines()
    hosts = [attempt.split()[0] for attempt in attempts]
    assert hosts == ([primary, install.PLAYWRIGHT_DOWNLOAD_MIRROR] if fallback else [primary])
    for index, attempt in enumerate(attempts):
        args = attempt.split()[1:]
        assert "--no-remove" in args
        assert "--force" not in args
        assert ("--no-shell" in args) == (browser == "chromium")
        assert ("--with-deps" in args) == (sys.platform == "win32" and index == 0)
    assert "10% of 300 MiB" in messages
    assert "Downloading Chrome from https://example.invalid/browser.zip" in messages
    assert "Using proxy http://***@proxy.invalid:8080/path for downloads" in messages
    assert "Dependency warning: library not found" in messages
    if failure == "multiline":
        assert "at download (worker.js:42)" in messages
        assert any("server returned code 503" in message for message in messages)
        assert any("https://test/browser.zip" in message for message in messages)
    if failure == "disk":
        assert "Error: ENOSPC: no space left on device" in messages
    assert all("secret" not in message for message in messages)


def test_cancel_install_stops_download_worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    driver = tmp_path / "installer.py"
    worker = (
        "import socket, time; s = socket.socket(); s.bind(('127.0.0.1', 0)); "
        "print('ready', s.getsockname()[1], flush=True); time.sleep(15)"
    )
    driver.write_text(f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {worker!r}])\n")

    monkeypatch.setattr(install, "PLAYWRIGHT_BROWSERS_PATH", tmp_path)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setattr(install, "compute_driver_executable", lambda: (sys.executable, str(driver)))

    async def run() -> None:
        port = 0

        def on_output(message: str) -> None:
            nonlocal port
            if message.startswith("ready "):
                port = int(message.split()[1])
                scope.cancel()

        with anyio.fail_after(5), anyio.CancelScope() as scope:
            monkeypatch.setattr(install.logger, "info", on_output)
            await install.install_playwright_browser("chromium")
        assert scope.cancelled_caught
        assert port
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))

    anyio.run(run)


def test_proxy_settings_unquotes_credentials_and_formats_ipv6(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        manager.GlobalConfig,
        "load",
        lambda: manager.GlobalConfig(proxy="socks5h://alice:p%40ss%3A1@[::1]:1080/"),
    )
    assert manager.proxy_settings() == {
        "server": "socks5://[::1]:1080",
        "username": "alice",
        "password": "p@ss:1",
    }


def test_installer_preserves_split_utf8_and_line_endings() -> None:
    async def run() -> None:
        reader = asyncio.StreamReader()
        first = "a" * 4095 + "\u20ac"
        second = "b" * 4092
        reader.feed_data((first + "\n" + second + "\r\n" + "c" * 70000 + "\nlast").encode())
        reader.feed_eof()
        lines: list[str] = []

        async def collect(line: str) -> None:
            lines.append(line)

        await install.read_stream(reader, collect)
        assert lines[:2] == [first, second]
        assert "".join(lines[2:-1]) == "c" * 70000
        assert lines[-1] == "last"
        assert all(lines)

    anyio.run(run)


@pytest.mark.parametrize(
    "value", ["http://host:0", "host:99999", "socks4a://localhost", "http://host/path", "https://host:443"]
)
def test_proxy_settings_reject_invalid_addresses(value: str) -> None:
    with pytest.raises(ValueError, match="invalid proxy"):
        manager.GlobalConfig(proxy=value)


@pytest.mark.parametrize(
    ("raw", "endpoint"),
    [("localhost:8080", "http://localhost:8080"), ("socks://user:pass@host", "socks5://user:pass@host")],
)
def test_proxy_shorthand_preserves_saved_value(raw: str, endpoint: str) -> None:
    settings = manager.GlobalConfig(proxy=raw)
    assert settings.proxy == raw
    assert proxy_url(settings.proxy) == endpoint
