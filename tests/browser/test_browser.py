import asyncio
import logging
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
lazy from playwright.async_api import BrowserType, Playwright

import app.browser.install as install
import app.browser.manager as manager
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
    browser = SimpleNamespace(launch_persistent_context=AsyncMock(return_value=context))
    monkeypatch.setattr(manager, "_acquire_browser_type", AsyncMock(return_value=(browser, "chromium", None, "test")))
    monkeypatch.setattr(manager, "proxy_settings", lambda: None)
    monkeypatch.setattr(manager, "logger", Mock())

    async def run() -> None:
        with pytest.raises(RuntimeError, match="result unknown"):
            async with manager.get_persistent_context(tmp_path):
                raise RuntimeError("result unknown")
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


def test_cancel_install_stops_download_worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    driver = tmp_path / "installer.py"
    worker = (
        "import socket, time; s = socket.socket(); s.bind(('127.0.0.1', 0)); "
        "print('ready', s.getsockname()[1], flush=True); time.sleep(15)"
    )
    driver.write_text(f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {worker!r}])\n")

    async def no_mirror() -> None:
        return None

    monkeypatch.setattr(install, "find_best_mirror", no_mirror)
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
