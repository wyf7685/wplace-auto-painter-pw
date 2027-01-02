import json
from pathlib import Path
from typing import cast

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication
from qfluentwidgets import BodyLabel, ComboBox, LineEdit

from app import const
from app.config import UsersConfig
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.forms.adapters import PurchaseAdapter
from app.gui.config.sections import Section
from app.gui.widgets import ConfirmDialog
from app.i18n import tr
from app.schemas.fields import FieldPath
from tests.config.gui.helpers import fill_valid_user, reload_users, save_users


def test_nondefault_paint_mode_survives_switch_save_and_reload(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    source = fill_valid_user(editor, tmp_path)
    first = editor.session.users[0].key
    mode = cast("ComboBox", editor.user_detail_card.adapters[("paint_input_mode",)].control)
    mode.setCurrentIndex(2)
    second = editor.session.add_user()
    editor.select_user(second.key)
    fill_valid_user(editor, tmp_path)
    editor.select_user(first)
    assert editor.user_detail_card.value(("paint_input_mode",)) == "space_drag_retrace"
    assert save_users(editor).success
    assert not editor.has_unsaved_changes()
    assert editor.user_detail_card.value(("_template_source",)) == ""
    source.unlink()
    assert save_users(editor).success
    payload = json.loads(const.USERS_CONFIG_FILE.read_text(encoding="utf-8"))
    assert payload["users"][0]["paint_input_mode"] == "space_drag_retrace"
    reload_users(editor)
    editor.select_user(editor.session.users[0].key)
    assert editor.user_detail_card.value(("paint_input_mode",)) == "space_drag_retrace"


def test_invalid_draft_switches_users_and_dirty_query_is_pure(
    config_editor: tuple[QApplication, ConfigEditorWidget],
) -> None:
    _, editor = config_editor
    first = editor.session.users[0].key
    editor.user_detail_card.set_value(("selected_area",), "1,2,")
    editor.user_detail_card.set_value(("template", "coords"), "half entered")
    second = editor.session.add_user()
    editor.select_user(second.key)
    editor.select_user(first)
    assert editor.user_detail_card.value(("selected_area",)) == "1,2,"
    assert editor.user_detail_card.value(("template", "coords")) == "half entered"
    before = editor.session.snapshot((Section.USERS,))
    assert editor.has_unsaved_changes()
    assert editor.user_detail_card.value(("selected_area",)) == before.users[0].fields[("selected_area",)]


def test_edit_then_revert_restores_clean_state(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    _, editor = config_editor
    control = cast("LineEdit", editor.user_detail_card.adapters[("identifier",)].control)
    original = control.text()
    control.setText("changed")
    assert editor.has_unsaved_changes()
    control.setText(original)
    assert not editor.has_unsaved_changes()


def test_purchase_branch_inputs_survive_mode_and_user_switches(
    config_editor: tuple[QApplication, ConfigEditorWidget],
) -> None:
    _, editor = config_editor
    first = editor.session.users[0].key
    purchase = cast("PurchaseAdapter", editor.user_detail_card.adapters[("auto_purchase",)])
    assert [purchase.mode.itemText(index) for index in range(purchase.mode.count())] == [
        tr("config.choice.auto_purchase.none"),
        tr("config.choice.auto_purchase.max_charges"),
        tr("config.choice.auto_purchase.charges"),
    ]
    purchase.mode.setCurrentIndex(1)
    purchase.target.setText("123")
    purchase.retain.setText("456")
    purchase.mode.setCurrentIndex(2)
    purchase.mode.setCurrentIndex(0)
    second = editor.session.add_user()
    editor.select_user(second.key)
    editor.select_user(first)
    purchase.mode.setCurrentIndex(1)
    assert purchase.target.text() == "123"
    assert purchase.retain.text() == "456"


@pytest.mark.parametrize(
    ("path", "corrected"),
    [(("identifier",), "repaired-user"), (("template", "coords"), "1,2,3,4")],
)
def test_loaded_user_missing_required_field_blocks_save_until_corrected(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, path: FieldPath, corrected: str
) -> None:
    app, editor = config_editor
    fill_valid_user(editor, tmp_path)
    assert save_users(editor).success
    raw = json.loads(const.USERS_CONFIG_FILE.read_text(encoding="utf-8"))
    parent = raw["users"][0]
    for part in path[:-1]:
        parent = parent[part]
    del parent[path[-1]]
    original = json.dumps(raw)
    const.USERS_CONFIG_FILE.write_text(original, encoding="utf-8")
    reload_users(editor)
    form = editor.user_detail_card
    control = cast("LineEdit", form.adapters[path].control)
    assert control.text() == ""
    assert not editor.has_unsaved_changes()

    result = save_users(editor, show_message=True)
    app.processEvents()

    assert not result.success
    assert [issue.path for issue in result.issues] == [path]
    assert result.issues[0].message in [label.text() for label in form.findChildren(BodyLabel) if label.isVisible()]
    assert QApplication.focusWidget() is control
    assert const.USERS_CONFIG_FILE.read_text(encoding="utf-8") == original

    control.setText(corrected)
    assert save_users(editor).success
    saved = UsersConfig.model_validate_json(const.USERS_CONFIG_FILE.read_text(encoding="utf-8")).users[0]
    if path == ("identifier",):
        assert saved.identifier == corrected
    else:
        assert saved.template.coords.as_tuple() == (1, 2, 3, 4)
    assert not editor.has_unsaved_changes()


def test_removing_middle_user_preserves_other_drafts(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    first = editor.session.users[0].key
    editor.user_detail_card.set_value(("identifier",), "first")
    middle = editor.session.add_user()
    last = editor.session.add_user()
    editor.select_user(last.key)
    editor.user_detail_card.set_value(("identifier",), "last")
    editor.select_user(middle.key)
    editor.user_detail_card.set_value(("identifier",), "removed")
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
    editor._sidebar.remove_user_btn.click()
    assert [user.key for user in editor.session.users] == [first, last.key]
    assert editor.session.get_user(first).fields[("identifier",)] == "first"
    assert editor.session.get_user(last.key).fields[("identifier",)] == "last"


@pytest.mark.parametrize("action", ["rename", "remove"])
@pytest.mark.parametrize("count", [2, 3])
def test_identifier_conflicts_refresh_related_users_without_discarding_other_errors(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    action: str,
    count: int,
) -> None:
    app, editor = config_editor
    keys = [editor.session.users[0].key]
    keys.extend(editor.session.add_user().key for _ in range(count - 1))
    for key in keys:
        editor.select_user(key)
        fill_valid_user(editor, tmp_path)
        editor.user_detail_card.set_value(("identifier",), "duplicate")
    other = editor.session.add_user()
    editor.select_user(other.key)
    fill_valid_user(editor, tmp_path)
    editor.user_detail_card.set_value(("identifier",), "")
    editor.user_detail_card.set_value(("selected_area",), "invalid")

    result = save_users(editor)
    assert not result.success
    other_issues = tuple(issue for issue in result.issues if issue.user_key == other.key)
    assert {issue.path for issue in other_issues} == {("identifier",), ("selected_area",)}

    editor.select_user(keys[0])
    if action == "rename":
        editor.user_detail_card.set_value(("identifier",), "renamed")
    else:
        monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
        editor._sidebar.remove_user_btn.click()
    app.processEvents()

    expected_conflicts = set(keys[1:]) if count > 2 else set()
    assert {issue.user_key for issue in editor.issues if issue.user_key in keys} == expected_conflicts
    assert tuple(issue for issue in editor.issues if issue.user_key == other.key) == other_issues
    for index, user in enumerate(editor.session.users):
        item = editor._sidebar.users_list.item(index)
        assert bool(item.data(Qt.ItemDataRole.UserRole)) == (user.key in expected_conflicts or user.key == other.key)
        if user.key == other.key:
            assert item.toolTip() == tr("config.errors.count", count=len(other_issues))
    editor.select_user(other.key)
    form = editor.user_detail_card
    assert form.value(("identifier",)) == ""
    assert form.value(("selected_area",)) == "invalid"
    visible_errors = [label.text() for label in form.findChildren(BodyLabel) if label.isVisible()]
    assert all(issue.message in visible_errors for issue in other_issues)

    form.set_value(("identifier",), "other")
    form.set_value(("selected_area",), "")
    if expected_conflicts:
        editor.select_user(keys[1])
        editor.user_detail_card.set_value(("identifier",), "second-name")
    assert not editor.issues
    assert not editor.error_summary.isVisible()
    assert save_users(editor).success
    assert not editor.has_unsaved_changes()


def test_unknown_enum_is_preserved_and_reported(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    _, editor = config_editor
    const.USERS_CONFIG_FILE.write_text(json.dumps({"users": [{"paint_input_mode": "future-mode"}]}), encoding="utf-8")
    reload_users(editor)
    form = editor.user_detail_card
    assert form.value(("paint_input_mode",)) == "future-mode"
    result = save_users(editor)
    assert not result.success
    assert any(issue.path == ("paint_input_mode",) for issue in result.issues)
    assert form.value(("paint_input_mode",)) == "future-mode"
