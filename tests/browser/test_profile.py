import shutil
from pathlib import Path
from threading import Barrier

import anyio
import pytest

from app.browser import profile
from app.exception import BrowserNotAvailable


@pytest.fixture
def account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(profile.const, "PLAYWRIGHT_BROWSERS_PATH", tmp_path / "browsers")
    return tmp_path / "account"


def _executable(build: str) -> str:
    return str(profile.const.PLAYWRIGHT_BROWSERS_PATH / build / "bin" / "browser")


def _write(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)


@pytest.mark.parametrize(
    ("name", "ignored", "retained"),
    [
        (
            "chromium",
            ["Crashpad/a.dmp", "Default/Cache/a", "Default/Code Cache/b", "Default/GPUCache/c", "SingletonLock"],
            ["Local State", "Default/Network/Cookies", "Default/Service Worker/CacheStorage/a", "Default/IndexedDB/b"],
        ),
        ("firefox", ["cache2/entry", "parent.lock", "minidumps/a"], ["cookies.sqlite", "storage/default/Cache/data"]),
        ("webkit", ["Cache/version/a"], ["CacheStorage/record", "LocalStorage/a", "Databases/a"]),
    ],
)
def test_profile_copy_excludes_only_browser_owned_paths(
    account: Path, name: str, ignored: list[str], retained: list[str]
) -> None:
    legacy = account / name
    for path in ignored + retained:
        _write(legacy / path, "legacy")
    build = f"{name}-42"
    target = anyio.run(profile.prepare_profile, account, name, None, _executable(build))
    assert target == account / build
    assert all(not (target / path).exists() for path in ignored)
    for path in retained:
        assert (target / path).read_text() == "legacy"
        (target / path).write_text("new")
    reopened = anyio.run(profile.prepare_profile, account, name, None, _executable(build))
    assert all((reopened / path).read_text() == "new" for path in retained)
    assert all((legacy / path).read_text() == "legacy" for path in ignored + retained)


def test_migration_uses_closest_older_generation_of_the_same_engine(account: Path) -> None:
    for folder in ("chromium", "chromium-9", "chromium-10", "chromium-14", "firefox-11", ".chromium-11-partial"):
        _write(account / folder / "state", folder)
    target = anyio.run(profile.prepare_profile, account, "chromium", None, _executable("chromium-12"))
    assert (target / "state").read_text() == "chromium-10"
    earlier = anyio.run(profile.prepare_profile, account, "chromium", None, _executable("chromium-8"))
    assert (earlier / "state").read_text() == "chromium"


def test_downgrade_without_an_older_profile_starts_fresh(account: Path) -> None:
    _write(account / "webkit-14/state", "newer")
    target = anyio.run(profile.prepare_profile, account, "webkit", None, _executable("webkit-11"))
    assert target == account / "webkit-11"
    assert not (target / "state").exists()


@pytest.mark.parametrize("channel", ["chrome", "msedge"])
def test_system_browser_keeps_its_own_profile(account: Path, channel: str) -> None:
    _write(account / "chromium/state", "managed")
    _write(account / f"chromium_{channel}" / "state", channel)
    target = anyio.run(profile.prepare_profile, account, "chromium", channel, _executable("chromium-12"))
    assert (target / "state").read_text() == channel
    assert not (account / "chromium-12").exists()


@pytest.mark.parametrize("cancel", [True, False])
def test_interrupted_migration_never_publishes_a_partial_profile(
    account: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    _write(account / "firefox/state", "complete")
    executable = _executable("firefox-23")

    async def run() -> None:
        def interrupt(source: str, destination: Path) -> None:
            shutil.copy2(source, destination)
            if cancel:
                anyio.from_thread.run_sync(scope.cancel)
            else:
                raise OSError("disk full")

        with monkeypatch.context() as patch, anyio.CancelScope() as scope:
            patch.setattr(profile, "copy2", interrupt)
            if cancel:
                await profile.prepare_profile(account, "firefox", None, executable)
            else:
                with pytest.raises(BrowserNotAvailable, match="disk full"):
                    await profile.prepare_profile(account, "firefox", None, executable)
        assert scope.cancelled_caught is cancel

    anyio.run(run)
    assert list(account.iterdir()) == [account / "firefox"]
    target = anyio.run(profile.prepare_profile, account, "firefox", None, executable)
    assert (target / "state").read_text() == "complete"


def test_concurrent_publication_shares_complete_profile(account: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(account / "chromium/state", "complete")
    ready = Barrier(2, timeout=5)

    def copy(source: str, destination: Path) -> None:
        shutil.copy2(source, destination)
        ready.wait()

    monkeypatch.setattr(profile, "copy2", copy)

    async def run() -> None:
        async def prepare() -> None:
            path = await profile.prepare_profile(account, "chromium", None, _executable("chromium-12"))
            assert await anyio.Path(path, "state").read_text() == "complete"

        async with anyio.create_task_group() as group:
            group.start_soon(prepare)
            group.start_soon(prepare)

    anyio.run(run)
    assert {path.name for path in account.iterdir()} == {"chromium", "chromium-12"}


def test_profile_never_follows_links(account: Path) -> None:
    _write(account / "webkit/state", "kept")
    outside = account.parent / "outside"
    _write(outside / "private", "external")
    try:
        (account / "webkit/link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    target = anyio.run(profile.prepare_profile, account, "webkit", None, _executable("webkit-12"))
    assert not (target / "link").exists(follow_symlinks=False)
    (account / "webkit-13").symlink_to(outside, target_is_directory=True)
    with pytest.raises(BrowserNotAvailable, match="Unsafe"):
        anyio.run(profile.prepare_profile, account, "webkit", None, _executable("webkit-13"))
