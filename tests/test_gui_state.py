from pathlib import Path

import pytest

from app.gui.controller import GUIStateStore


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
    assert restored.dismissed_update_version == "2.0"
    assert restored.cached_release_notes is not None
    assert restored.cached_release_notes.pending_first_boot
    assert restored.cached_release_notes.release_notes == "Upgrade"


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
