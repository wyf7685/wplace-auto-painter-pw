import json
from pathlib import Path
from uuid import uuid4

import pytest
from PySide6.QtWidgets import QApplication

from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.persistence import SaveResult
from app.gui.config.sections import Section
from app.gui.widgets import ConfirmDialog
from app.i18n import tr
from tests.config.gui.helpers import fill_valid_user, reload_users, save_users


def _prepare_start(editor: ConfigEditorWidget) -> SaveResult:
    results: list[SaveResult] = []
    editor.request_save(results.append, show_message=False, scope="start")
    editor.finish_pending_operations()
    assert len(results) == 1
    return results[0]


def test_account_edits_locked_during_runtime(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    _, editor = config_editor
    form = editor.user_detail_card
    form.set_value(("identifier",), "original")
    form.set_value(("credentials", "token"), "original-token")
    editor.set_runtime_active(True)
    form.set_value(("identifier",), "blocked")
    form.set_value(("credentials", "token"), "blocked-token")
    assert not editor.add_user_btn.isEnabled()
    assert not editor.remove_user_btn.isEnabled()
    fields = editor.session.users[0].fields
    assert fields[("identifier",)] == "original"
    assert fields[("credentials", "token")] == "original-token"
    editor.set_runtime_active(False)
    form.set_value(("identifier",), "renamed")
    assert fields[("identifier",)] == "renamed"


def test_save_preserves_remaining_draft_key_until_reload(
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

    editor.select_user(first)
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
    editor.remove_user_btn.click()
    assert editor.session.selected_key == second
    form.set_value(("identifier",), "  gamma  ")
    assert save_users(editor).success
    assert [user.key for user in editor.session.users] == [second]
    saved = json.loads(editor.users_file.read_text(encoding="utf-8"))
    assert [user["identifier"] for user in saved["users"]] == ["gamma"]

    reload_users(editor)
    assert [user.key for user in editor.session.users] == ["user-1"]
    assert editor.session.selected_key == "user-1"
    assert editor.session.users[0].fields[("identifier",)] == "gamma"
    assert not editor.has_unsaved_changes()


def test_failed_users_reload_keeps_draft(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    editor.user_detail_card.set_value(("identifier",), "draft-name")
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
    editor.users_file.write_text("{", encoding="utf-8")

    reload_users(editor)

    assert editor.session.users[0].fields[("identifier",)] == "draft-name"
    assert editor.session.has_users_changes()
    assert not editor.user_detail_card.isEnabled()
    assert editor.users_file.read_text(encoding="utf-8") == "{"


def test_reload_after_initial_failure_enables_users_but_start_still_checks_template(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    users_file = tmp_path / "users.json"
    users_file.write_text("{", encoding="utf-8")
    editor = ConfigEditorWidget(
        global_file=tmp_path / "global.json",
        users_file=users_file,
        templates_dir=tmp_path / "templates",
    )
    try:
        editor.finish_pending_operations()
        assert not editor.user_detail_card.isEnabled()
        user = {
            "identifier": "Alice",
            "credentials": {"token": "redacted-test-token"},
            "template": {"file_id": str(uuid4()), "coords": {"tlx": 1, "tly": 2, "pxx": 3, "pxy": 4}},
        }
        original = json.dumps({"users": [user]})
        users_file.write_text(original, encoding="utf-8")
        editor.reload_from_disk(Section.USERS)
        editor.finish_pending_operations()
        assert editor.user_detail_card.isEnabled()
        assert editor.session.users[0].fields[("identifier",)] == "Alice"
        assert not editor.has_unsaved_changes()

        result = _prepare_start(editor)
        assert [issue.path for issue in result.issues] == [("_template_source",)]
        assert users_file.read_text(encoding="utf-8") == original
        assert not editor.global_file.exists()
    finally:
        editor.finish_pending_operations()
        editor.user_detail_card.preview.set_source(None, None)
        editor.close()
        editor.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("section", Section)
def test_start_rejected_when_checked_section_failed_to_load(
    config_editor: tuple[QApplication, ConfigEditorWidget], section: Section
) -> None:
    _, editor = config_editor
    expected_path = editor.global_file if section is Section.GLOBAL else editor.users_file
    expected_path.write_text("{", encoding="utf-8")
    editor.reload_from_disk(section)
    editor.finish_pending_operations()

    result = _prepare_start(editor)

    assert not result.success
    assert not result.saved_scopes
    assert result.error == tr("config.load.read_failed", path=expected_path)


def test_start_saves_dirty_users_through_editor(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    editor.user_detail_card.set_value(("identifier",), "paint-user")
    assert editor.has_unsaved_changes()

    result = _prepare_start(editor)

    assert result.success
    assert result.saved_scopes == {Section.USERS}
    assert not editor.global_file.exists()
    assert not editor.has_unsaved_changes()
    saved = json.loads(editor.users_file.read_text(encoding="utf-8"))
    assert [user["identifier"] for user in saved["users"]] == ["paint-user"]
    assert (editor.templates_dir / f"{saved['users'][0]['template']['file_id']}.png").exists()
