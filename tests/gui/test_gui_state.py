import sys
from pathlib import Path

import pytest

from app.gui.state import GUIStateStore


def test_legacy_geometry_and_pending_notes_survive_session_boundary(tmp_path: Path) -> None:
    path = tmp_path / "gui_state.json"
    path.write_text(
        '{"main_window":{"top_left":[-800,42],"size":[960,720]},'
        '"cached_release_notes":{"version":"1.0","release_notes":"Upgrade","pending_first_boot":true}}',
        encoding="utf-8",
    )
    store = GUIStateStore(path)
    state = store.load()
    state.dismissed_update_version = "2.0"
    store.save(state)
    state.main_window.top_left = None
    restored = store.load()
    assert restored.main_window.top_left == (-800, 42)
    assert restored.main_window.size == (960, 720)
    assert not restored.main_window.sidebar_expanded
    assert restored.dismissed_update_version == "2.0"
    assert restored.cached_release_notes is not None
    assert restored.cached_release_notes.pending_first_boot
    assert restored.cached_release_notes.release_notes == "Upgrade"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing semantics")
@pytest.mark.parametrize("persistent", [False, True])
def test_state_replace_with_concurrent_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persistent: bool
) -> None:
    store = GUIStateStore(tmp_path / "gui_state.json")
    state = store.load()
    state.last_seen_version = "1.0"
    store.save(state)
    state.last_seen_version = "2.0"
    replace = Path.replace
    blocked = False

    def replace_with_reader(source: Path, target: Path) -> Path:
        nonlocal blocked
        if blocked and not persistent:
            return replace(source, target)
        blocked = True
        with source.open("rb"):
            return replace(source, target)

    monkeypatch.setattr(Path, "replace", replace_with_reader)
    if persistent:
        with pytest.raises(PermissionError) as error:
            store.save(state)
        assert getattr(error.value, "winerror", None) == 32
        assert store.load().last_seen_version == "1.0"
    else:
        store.save(state)
        assert store.load().last_seen_version == "2.0"
    assert not list(tmp_path.glob(".gui_state.json.*.tmp"))


def test_failed_replace_preserves_previous_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = GUIStateStore(tmp_path / "data" / "gui_state.json")
    state = store.load()
    state.last_seen_version = "1.0"
    store.save(state)
    state.last_seen_version = "2.0"

    def reject(_source: Path, _target: Path) -> None:
        raise PermissionError

    monkeypatch.setattr(Path, "replace", reject)
    with pytest.raises(PermissionError):
        store.save(state)
    assert store.load().last_seen_version == "1.0"


def test_invalid_state_is_preserved_before_new_session_is_written(tmp_path: Path) -> None:
    path = tmp_path / "gui_state.json"
    path.write_bytes(b"{broken")
    store = GUIStateStore(path)
    state = store.load()
    state.last_seen_version = "1.2.3"
    store.save(state)
    store.save(state)
    (backup,) = tmp_path.glob("gui_state.json.*.bak")
    assert backup.read_bytes() == b"{broken"
    assert store.load().last_seen_version == "1.2.3"


def test_transient_state_read_failure_disables_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "gui_state.json"
    path.write_bytes(b'{"last_seen_version":"1.0"}')
    store = GUIStateStore(path)

    def deny_read(_path: Path) -> bytes:
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", deny_read)
        state = store.load()
    state.last_seen_version = "2.0"
    store.save(state)
    assert store.load().last_seen_version == "1.0"
