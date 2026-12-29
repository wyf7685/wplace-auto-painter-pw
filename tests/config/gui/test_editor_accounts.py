import json
from pathlib import Path
from uuid import uuid4

import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.persistence import SaveIntent, SaveResult
from app.gui.config.sections import Section
from app.gui.widgets import ConfirmDialog
from app.i18n import tr
from app.schemas.fields import RawValue
from tests.config.gui.helpers import fill_valid_user, reload_users, save_users, wait_until


def _raw_user(identifier: str, *, token: str = "redacted-test-token") -> dict[str, RawValue]:  # noqa: S107
    return {
        "identifier": identifier,
        "credentials": {"token": token},
        "template": {
            "file_id": str(uuid4()),
            "coords": {"tlx": 1, "tly": 2, "pxx": 3, "pxy": 4},
        },
    }


def _application() -> QApplication:
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


def _close_editor(app: QApplication, editor: ConfigEditorWidget) -> None:
    editor.finish_pending_operations()
    editor.user_detail_card.preview.set_source(None, None)
    editor.close()
    editor.deleteLater()
    app.processEvents()


def _save_scope(editor: ConfigEditorWidget, scope: SaveIntent, *, show_message: bool = False) -> SaveResult:
    results: list[SaveResult] = []
    loop = QEventLoop()
    timer = QTimer(loop)
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)

    def completed(result: SaveResult) -> None:
        results.append(result)
        loop.quit()

    editor.request_save(completed, show_message=show_message, scope=scope)
    timer.start(10000)
    if not results:
        loop.exec()
    timer.stop()
    assert results, "Configuration save did not finish"
    return results[0]


def test_initial_users_load_emits_accounts_changed_after_ready(tmp_path: Path) -> None:
    app = _application()
    users_file = tmp_path / "users.json"
    users_file.write_text(
        json.dumps(
            {
                "users": [
                    _raw_user("Alice", token="secret-token-alice"),  # noqa: S106
                    _raw_user("Bob", token="secret-token-bob"),  # noqa: S106
                ]
            }
        ),
        encoding="utf-8",
    )
    editor = ConfigEditorWidget(
        global_file=tmp_path / "global.json",
        users_file=users_file,
        templates_dir=tmp_path / "templates",
    )
    events: list[tuple[str, bool, dict[str, str], dict[str, str]]] = []
    editor.accounts_reloaded.connect(
        lambda: events.append(("reloaded", editor.accounts_ready, editor.accounts(), editor.persisted_accounts()))
    )
    editor.accounts_changed.connect(
        lambda: events.append(("changed", editor.accounts_ready, editor.accounts(), editor.persisted_accounts()))
    )
    try:
        assert not editor.accounts_ready
        assert editor.accounts() == {}
        assert editor.persisted_accounts() == {}
        assert events == []

        editor.finish_pending_operations()

        assert editor.accounts_ready
        assert editor.accounts() == {"user-1": "Alice", "user-2": "Bob"}
        assert editor.persisted_accounts() == {"user-1": "Alice", "user-2": "Bob"}
        assert events == [("changed", True, {"user-1": "Alice", "user-2": "Bob"}, {"user-1": "Alice", "user-2": "Bob"})]
        assert "secret-token-alice" not in repr(events)
        assert "secret-token-bob" not in repr(events)
    finally:
        _close_editor(app, editor)


def test_accounts_signal_on_identifier_add_remove_and_runtime_lock(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    form = editor.user_detail_card
    accounts_events: list[dict[str, str]] = []
    reload_events: list[dict[str, str]] = []
    editor.accounts_changed.connect(lambda: accounts_events.append(editor.accounts()))
    editor.accounts_reloaded.connect(lambda: reload_events.append(editor.accounts()))

    form.set_value(("credentials", "token"), "secret-token-value")
    form.set_value(("credentials", "cf_clearance"), "secret-clearance-value")
    assert accounts_events == []

    form.set_value(("identifier",), "  Renamed  ")
    assert editor.accounts() == {"user-1": "Renamed"}
    assert editor.persisted_accounts() == {"user-1": "user-1"}
    assert accounts_events == [{"user-1": "Renamed"}]

    editor.add_user_btn.click()
    assert [user.key for user in editor.session.users] == ["user-1", "user-2"]
    assert editor.accounts() == {"user-1": "Renamed", "user-2": "user-1"}
    assert accounts_events[-1] == {"user-1": "Renamed", "user-2": "user-1"}
    assert editor.persisted_accounts() == {"user-1": "user-1"}

    editor.select_user("user-1")
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
    editor.remove_user_btn.click()
    assert [user.key for user in editor.session.users] == ["user-2"]
    assert editor.accounts() == {"user-2": "user-1"}
    assert accounts_events[-1] == {"user-2": "user-1"}
    assert editor.persisted_accounts() == {"user-1": "user-1"}
    assert reload_events == []

    editor.set_runtime_active(True)
    count = len(accounts_events)
    form.set_value(("identifier",), "blocked-during-runtime")
    assert editor.accounts() == {"user-2": "user-1"}
    assert len(accounts_events) == count
    editor.set_runtime_active(False)

    for value in (editor.accounts(), editor.persisted_accounts(), accounts_events):
        rendered = repr(value)
        assert "secret-token-value" not in rendered
        assert "secret-clearance-value" not in rendered
    assert reload_events == []


def test_save_emits_accounts_changed_and_reload_rekeys_after_users_reload(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    form = editor.user_detail_card
    form.set_value(("identifier",), "alpha")
    fill_valid_user(editor, tmp_path)
    assert save_users(editor).success
    first = editor.session.users[0].key
    editor.add_user_btn.click()
    second = editor.session.users[-1].key
    assert (first, second) == ("user-1", "user-2")
    form.set_value(("identifier",), "beta")
    fill_valid_user(editor, tmp_path)
    assert save_users(editor).success
    assert editor.persisted_accounts() == {"user-1": "alpha", "user-2": "beta"}

    events: list[tuple[str, bool, dict[str, str], dict[str, str]]] = []
    editor.accounts_reloaded.connect(
        lambda: events.append(("reloaded", editor.accounts_ready, editor.accounts(), editor.persisted_accounts()))
    )
    editor.accounts_changed.connect(
        lambda: events.append(("changed", editor.accounts_ready, editor.accounts(), editor.persisted_accounts()))
    )

    editor.select_user(first)
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
    editor.remove_user_btn.click()
    assert editor.accounts() == {"user-2": "beta"}
    assert editor.persisted_accounts() == {"user-1": "alpha", "user-2": "beta"}
    assert [event[0] for event in events] == ["changed"]

    form.set_value(("identifier",), "  gamma  ")
    assert editor.accounts() == {"user-2": "gamma"}
    assert editor.persisted_accounts() == {"user-1": "alpha", "user-2": "beta"}
    assert [event[0] for event in events] == ["changed", "changed"]

    saved_result = save_users(editor)
    assert saved_result.success
    assert [event[0] for event in events] == ["changed", "changed", "changed"]
    assert events[-1] == ("changed", True, {"user-2": "gamma"}, {"user-2": "gamma"})
    assert editor.accounts() == {"user-2": "gamma"}
    assert editor.persisted_accounts() == {"user-2": "gamma"}
    assert [user.key for user in editor.session.users] == ["user-2"]
    saved = json.loads(editor.users_file.read_text(encoding="utf-8"))
    assert [user["identifier"] for user in saved["users"]] == ["gamma"]
    assert all("redacted-test-token" not in repr(event) for event in events)

    reload_users(editor)
    assert [event[0] for event in events] == ["changed", "changed", "changed", "reloaded", "changed"]
    assert events[-2] == ("reloaded", True, {"user-1": "gamma"}, {"user-1": "gamma"})
    assert events[-1] == ("changed", True, {"user-1": "gamma"}, {"user-1": "gamma"})
    assert [user.key for user in editor.session.users] == ["user-1"]
    assert editor.session.selected_key == "user-1"
    assert editor.accounts() == {"user-1": "gamma"}
    assert editor.persisted_accounts() == {"user-1": "gamma"}


def test_global_save_does_not_emit_accounts_changed(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    _, editor = config_editor
    events: list[dict[str, str]] = []
    editor.accounts_changed.connect(lambda: events.append(editor.accounts()))
    editor.global_form.set_value(("check_update",), False)

    result = _save_scope(editor, Section.GLOBAL)

    assert result.success
    assert result.saved_scopes == {Section.GLOBAL}
    assert events == []


def test_failed_users_reload_keeps_accounts_and_emits_nothing(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    editor.user_detail_card.set_value(("identifier",), "draft-name")
    events: list[str] = []
    editor.accounts_reloaded.connect(lambda: events.append("reloaded"))
    editor.accounts_changed.connect(lambda: events.append("changed"))
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
    editor.users_file.write_text("{", encoding="utf-8")

    reload_users(editor)

    assert editor.accounts_ready
    assert editor.accounts() == {"user-1": "draft-name"}
    assert editor.persisted_accounts() == {"user-1": "user-1"}
    assert events == []
    assert not editor.user_detail_card.isEnabled()
    assert editor.users_file.read_text(encoding="utf-8") == "{"


def test_initial_users_load_failure_is_not_ready_until_reload(tmp_path: Path) -> None:
    app = _application()
    users_file = tmp_path / "users.json"
    users_file.write_text("{", encoding="utf-8")
    editor = ConfigEditorWidget(
        global_file=tmp_path / "global.json",
        users_file=users_file,
        templates_dir=tmp_path / "templates",
    )
    events: list[tuple[str, bool, dict[str, str], dict[str, str]]] = []
    editor.accounts_reloaded.connect(
        lambda: events.append(("reloaded", editor.accounts_ready, editor.accounts(), editor.persisted_accounts()))
    )
    editor.accounts_changed.connect(
        lambda: events.append(("changed", editor.accounts_ready, editor.accounts(), editor.persisted_accounts()))
    )
    try:
        editor.finish_pending_operations()
        assert not editor.accounts_ready
        assert editor.accounts() == {}
        assert editor.persisted_accounts() == {}
        assert events == []
        assert not editor.user_detail_card.isEnabled()

        users_file.write_text(json.dumps({"users": [_raw_user("Alice")]}), encoding="utf-8")
        editor.reload_from_disk(Section.USERS)
        editor.finish_pending_operations()

        assert editor.accounts_ready
        assert editor.accounts() == {"user-1": "Alice"}
        assert editor.persisted_accounts() == {"user-1": "Alice"}
        assert [event[0] for event in events] == ["reloaded", "changed"]
        expected = ("reloaded", True, {"user-1": "Alice"}, {"user-1": "Alice"})
        assert events == [expected, ("changed", True, {"user-1": "Alice"}, {"user-1": "Alice"})]
        assert all("redacted-test-token" not in repr(event) for event in events)
        assert editor.user_detail_card.isEnabled()
    finally:
        _close_editor(app, editor)


@pytest.mark.parametrize("section", Section)
def test_album_start_rejected_when_checked_section_failed_to_load(
    config_editor: tuple[QApplication, ConfigEditorWidget], section: Section
) -> None:
    app, editor = config_editor
    if section is Section.GLOBAL:
        editor.global_file.write_text("{", encoding="utf-8")
        expected_path = editor.global_file
    else:
        editor.users_file.write_text("{", encoding="utf-8")
        expected_path = editor.users_file
    editor.reload_from_disk(section)
    wait_until(lambda: not editor.is_busy)
    results: list[SaveResult] = []
    editor.request_save(results.append, show_message=False, scope="album_start")
    app.processEvents()

    assert len(results) == 1
    assert not results[0].success
    assert results[0].saved_scopes == frozenset()
    assert results[0].error == tr("config.load.read_failed", path=expected_path)


def test_album_start_skips_template_file_through_editor(tmp_path: Path) -> None:
    app = _application()
    users_file = tmp_path / "users.json"
    users_file.write_text(json.dumps({"users": [_raw_user("Alice")]}), encoding="utf-8")
    original = users_file.read_text(encoding="utf-8")
    editor = ConfigEditorWidget(
        global_file=tmp_path / "global.json",
        users_file=users_file,
        templates_dir=tmp_path / "templates",
    )
    try:
        editor.finish_pending_operations()
        assert editor.accounts_ready
        assert not editor.has_unsaved_changes()

        result = _save_scope(editor, "album_start")
        assert result.success
        assert result.saved_scopes == frozenset()
        assert not editor.global_file.exists()
        assert users_file.read_text(encoding="utf-8") == original

        started = _save_scope(editor, "start")
        assert not started.success
        assert [issue.path for issue in started.issues] == [("_template_source",)]
        assert users_file.read_text(encoding="utf-8") == original
    finally:
        _close_editor(app, editor)


def test_album_start_saves_dirty_users_through_editor(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    editor.user_detail_card.set_value(("identifier",), "album-user")
    assert editor.has_unsaved_changes()

    result = _save_scope(editor, "album_start")

    assert result.success
    assert result.saved_scopes == {Section.USERS}
    assert not editor.global_file.exists()
    assert editor.accounts() == {"user-1": "album-user"}
    assert editor.persisted_accounts() == {"user-1": "album-user"}
    assert not editor.has_unsaved_changes()
    saved = json.loads(editor.users_file.read_text(encoding="utf-8"))
    assert [user["identifier"] for user in saved["users"]] == ["album-user"]
    assert (editor.templates_dir / f"{saved['users'][0]['template']['file_id']}.png").exists()
