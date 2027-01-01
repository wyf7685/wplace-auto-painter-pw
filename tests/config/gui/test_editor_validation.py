import json
from pathlib import Path
from typing import LiteralString, cast

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QFocusEvent, QImage
from PySide6.QtWidgets import QApplication
from qfluentwidgets import BodyLabel, InfoBar, LineEdit

from app import const
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.editor.header import EditorStatus
from app.gui.config.forms.adapters import PurchaseAdapter
from app.gui.config.forms.feedback import ErrorCheckBox
from app.gui.config.sections import Section
from app.i18n import Lang, tr
from app.schemas.errors import ValidationErrorCode
from app.schemas.fields import FieldPath
from tests.config.gui.helpers import fill_valid_user, save_users, wait_for_editor, wait_preview_image


def test_proxy_focus_out_and_save_share_feedback(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    app, editor = config_editor
    assert not editor._sidebar.global_button._selected
    editor.select_globals()
    assert editor._sidebar.global_button._selected
    form = editor.global_form
    control = cast("LineEdit", form.adapters[("proxy",)].control)
    control.setFocus()
    control.setText("https://localhost:10809")
    assert not editor.error_summary.isVisible()
    editor._header.save_global_button.setFocus()
    app.processEvents()
    error = form._errors[("proxy",)]
    assert error.isVisible()
    assert error.text() == tr(ValidationErrorCode.PROXY_HTTPS.tr_key())
    assert error.sizeHint().height() == error.heightForWidth(error.width())
    assert error.height() == error.heightForWidth(error.width())
    assert control.isError()
    assert editor._sidebar.global_button.toolTip() == tr("config.errors.count", count=1)
    assert editor._header.status_label.text() == tr(EditorStatus.MODIFIED_INVALID.tr_key())
    before = editor.issues
    editor.request_save(scope=Section.GLOBAL, show_message=False)
    wait_for_editor(editor)
    assert editor.issues == before
    control.setText("localhost:99999")
    assert not control.isError()
    assert not editor.error_button.isVisible()
    assert not editor._sidebar.global_button.toolTip()
    QApplication.sendEvent(control, QFocusEvent(QEvent.Type.FocusOut))
    assert error.text() == tr(ValidationErrorCode.PROXY_PORT.tr_key())
    assert editor._sidebar.global_button.toolTip() == tr("config.errors.count", count=1)
    control.clear()
    QApplication.sendEvent(control, QFocusEvent(QEvent.Type.FocusOut))
    assert not editor.error_summary.isVisible()
    assert not editor._sidebar.global_button.toolTip()
    assert not const.GLOBAL_CONFIG_FILE.exists()


def test_blur_only_refreshes_related_constraints(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    _, editor = config_editor
    form = editor.user_detail_card

    def blur(name: LiteralString, value: str) -> None:
        form.set_value((name,), value)
        QApplication.sendEvent(form.adapters[(name,)].control, QFocusEvent(QEvent.Type.FocusOut))

    blur("selected_area", "1,2,")
    blur("max_paint_charges", "12")
    assert [issue.path for issue in editor.issues] == [("selected_area",), ("max_paint_charges",)]
    blur("min_paint_charges", "10")
    assert [issue.path for issue in editor.issues] == [("selected_area",)]
    second = editor.session.add_user()
    editor.select_user(second.key)
    blur("identifier", "user-1")
    assert {issue.user_key for issue in editor.issues if issue.path == ("identifier",)} == {"user-1", second.key}
    blur("identifier", "unique")
    assert [issue.path for issue in editor.issues] == [("selected_area",)]
    assert not form._errors[("selected_area",)].isVisible()
    editor.error_button.click()
    assert form.value(("selected_area",)) == "1,2,"
    assert form._errors[("selected_area",)].isVisible()


def test_purchase_blur_preserves_invalid_sibling(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    purchase = cast("PurchaseAdapter", editor.user_detail_card.adapters[("auto_purchase",)])
    purchase.mode.setCurrentIndex(1)
    purchase.target.setText("bad")
    purchase.retain.setText("-1")
    QApplication.sendEvent(purchase.target, QFocusEvent(QEvent.Type.FocusOut))
    QApplication.sendEvent(purchase.retain, QFocusEvent(QEvent.Type.FocusOut))
    assert [issue.path for issue in editor.issues] == [
        ("auto_purchase", "target_max"),
        ("auto_purchase", "retain_droplets"),
    ]
    before = editor.issues
    assert save_users(editor).issues == before
    purchase.mode.setCurrentIndex(2)
    assert [issue.path for issue in editor.issues] == [("auto_purchase", "retain_droplets")]
    assert purchase.target.text() == "bad"


def test_failed_import_keeps_other_field_errors(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    form = editor.user_detail_card
    form.set_value(("identifier",), "old-name")
    form.set_value(("min_paint_charges",), "-1")
    form.set_value(("_template_source",), str(tmp_path / "missing.png"))
    result = save_users(editor)
    assert [issue.path for issue in result.issues] == [
        ("_template_source",),
        ("credentials", "token"),
        ("min_paint_charges",),
    ]
    form.set_value(("identifier",), "new-name")
    assert form._errors[("credentials", "token")].text() == tr(ValidationErrorCode.TOKEN_EMPTY.tr_key())
    assert "old-name" not in form._errors[("credentials", "token")].text()
    assert not const.USERS_CONFIG_FILE.exists()


def test_template_change_only_clears_overlap_error(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    original = fill_valid_user(editor, tmp_path)
    form = editor.user_detail_card
    form.set_value(("selected_area",), "20,0,1,1")
    form.set_value(("min_paint_charges",), "-1")
    assert {issue.path for issue in save_users(editor).issues} == {("selected_area",), ("min_paint_charges",)}
    larger = tmp_path / "larger.png"
    image = QImage(30, 30, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.blue)
    assert image.save(str(larger))
    form.set_value(("_template_source",), str(larger))
    assert [issue.path for issue in editor.issues] == [("min_paint_charges",)]
    form.set_value(("min_paint_charges",), "30")
    assert save_users(editor).success
    form.set_value(("selected_area",), "bad")
    assert not save_users(editor).success
    form.set_value(("_template_source",), str(original))
    assert [issue.path for issue in editor.issues] == [("selected_area",)]


def test_editor_retranslates_existing_feedback_without_reloading(
    config_editor: tuple[QApplication, ConfigEditorWidget], isolated_lang: Lang
) -> None:
    _, editor = config_editor
    form = editor.user_detail_card
    path = ("selected_area",)
    form.set_value(path, "1,2,")
    form.field_blurred.emit(path)
    const.GLOBAL_CONFIG_FILE.write_text("{", encoding="utf-8")
    editor.reload_from_disk(Section.GLOBAL)
    wait_for_editor(editor)
    isolated_lang.set_language("en_US" if isolated_lang.get_language() != "en_US" else "zh_CN")
    editor.retranslate()
    assert form.value(path) == "1,2,"
    assert form._errors[path].text() == tr("config.validation.selected_area_format")
    assert editor._header.status_label.text() == tr(EditorStatus.MODIFIED_INVALID.tr_key())
    summary = tr("config.errors.count", count=1)
    assert editor._sidebar.users_list.item(0).toolTip() == summary
    assert editor.error_summary.text() == tr("config.load.read_failed", path=const.GLOBAL_CONFIG_FILE) + "\n" + summary


def test_boolean_repair_clears_control_warning(
    config_editor: tuple[QApplication, ConfigEditorWidget], isolated_lang: Lang
) -> None:
    app, editor = config_editor
    const.GLOBAL_CONFIG_FILE.write_text('{"check_update":0}', encoding="utf-8")
    editor.reload_from_disk(Section.GLOBAL)
    wait_for_editor(editor)
    editor.select_globals()
    app.processEvents()
    control = editor.global_form.adapters[("check_update",)].control
    assert isinstance(control, ErrorCheckBox)
    isolated_lang.set_language("en_US")
    editor.global_form.retranslate()
    assert control.text() == tr("config.value.invalid")
    assert control._error
    error = editor.global_form._errors[("check_update",)]
    assert error.isVisible()
    line_height = error.heightForWidth(error.width())
    assert error.sizeHint().height() == line_height
    assert error.height() < line_height * 2
    control.click()
    isolated_lang.set_language("zh_CN")
    editor.global_form.retranslate()
    assert not control.text()
    assert not control._error
    assert not editor.issues


@pytest.mark.parametrize(
    ("mode_index", "field"),
    [(1, "target_max"), (1, "retain_droplets"), (2, "retain_droplets")],
)
def test_purchase_parameters_focus_invalid_child_then_save_zero(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    tmp_path: Path,
    isolated_lang: Lang,
    mode_index: int,
    field: LiteralString,
) -> None:
    app, editor = config_editor
    fill_valid_user(editor, tmp_path)
    purchase = cast("PurchaseAdapter", editor.user_detail_card.adapters[("auto_purchase",)])
    purchase.mode.setCurrentIndex(mode_index)
    control = purchase.target if field == "target_max" else purchase.retain

    for language in ("zh_CN", "en_US"):
        isolated_lang.set_language(language)
        for invalid in ("-1", "not-a-number"):
            editor._header.save_users_button.setFocus()
            control.setText(invalid)

            result = save_users(editor, show_message=True)
            app.processEvents()

            assert not result.success
            assert [issue.path for issue in result.issues] == [("auto_purchase", field)]
            issue = result.issues[0]
            label = tr(f"config.fields.users.auto_purchase.{field}.label")
            key = "nonnegative_integer" if invalid == "-1" else "integer_required"
            assert issue.message == tr("config.validation." + key, field=label)
            visible_errors = [
                label.text() for label in editor.user_detail_card.findChildren(BodyLabel) if label.isVisible()
            ]
            assert issue.message in visible_errors
            assert control.text() == invalid
            assert QApplication.focusWidget() is control
            assert editor.has_unsaved_changes()
            assert not const.USERS_CONFIG_FILE.exists()

            control.setText("0")
            assert not editor.issues

    assert save_users(editor).success
    payload = json.loads(const.USERS_CONFIG_FILE.read_text(encoding="utf-8"))
    saved = payload["users"][0]["auto_purchase"]
    assert saved[field] == 0
    assert not editor.has_unsaved_changes()


def test_next_purchase_error_focuses_each_invalid_parameter(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    app, editor = config_editor
    fill_valid_user(editor, tmp_path)
    purchase = cast("PurchaseAdapter", editor.user_detail_card.adapters[("auto_purchase",)])
    purchase.mode.setCurrentIndex(1)
    purchase.target.setText("-1")
    purchase.retain.setText("-2")

    result = save_users(editor, show_message=True)
    app.processEvents()

    assert [issue.path for issue in result.issues] == [
        ("auto_purchase", "target_max"),
        ("auto_purchase", "retain_droplets"),
    ]
    assert QApplication.focusWidget() is purchase.target
    form = editor.user_detail_card
    wait_preview_image(form.preview)
    app.processEvents()
    viewport = form.scroll_area.viewport()
    for widget in (purchase.target, form._errors[("auto_purchase", "target_max")]):
        assert viewport.rect().contains(widget.rect().translated(widget.mapTo(viewport, widget.rect().topLeft())))
    assert editor.error_button.text() == tr("config.errors.next")
    assert editor._header.status_label.text() == tr(EditorStatus.MODIFIED_INVALID.tr_key())
    editor.error_button.click()
    app.processEvents()
    assert QApplication.focusWidget() is purchase.retain
    assert purchase.target.text() == "-1"
    assert purchase.retain.text() == "-2"

    purchase.target.setText("0")
    assert editor.issues == (result.issues[1],)
    assert not purchase.target.isError()
    assert purchase.retain.isError()
    assert editor.error_button.isVisible()
    assert editor.error_button.text() == tr("config.errors.locate")
    purchase.target.setFocus()
    editor.error_button.click()
    app.processEvents()
    assert QApplication.focusWidget() is purchase.retain
    purchase.retain.setText("0")
    assert not editor.error_button.isVisible()


def test_negative_area_reports_origin_error(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    tmp_path: Path,
    isolated_lang: Lang,
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    for language in ("zh_CN", "en_US"):
        isolated_lang.set_language(language)
        editor.user_detail_card.set_value(("selected_area",), "")
        editor.user_detail_card.set_value(("selected_area",), "-1,0,10,10")
        expected = tr(ValidationErrorCode.SELECTED_AREA_ORIGIN.tr_key())
        assert editor.user_detail_card.preview.image.text() == expected
        result = save_users(editor)
        assert result.issues[0].message == expected
        assert not const.USERS_CONFIG_FILE.exists()


@pytest.mark.parametrize(
    ("field", "invalid", "valid", "message_key"),
    [
        ("min_paint_charges", "0", "30", "config.validation.positive_integer"),
        ("max_paint_charges", "0", "30", "config.validation.positive_integer"),
        ("max_paint_charges", "10", "30", ValidationErrorCode.MAX_CHARGES_TOO_LOW.tr_key()),
    ],
)
def test_charge_errors_focus_field_and_allow_corrected_save(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    tmp_path: Path,
    isolated_lang: Lang,
    field: LiteralString,
    invalid: str,
    valid: str,
    message_key: LiteralString,
) -> None:
    app, editor = config_editor
    fill_valid_user(editor, tmp_path)
    form = editor.user_detail_card
    control = cast("LineEdit", form.adapters[(field,)].control)

    for language in ("zh_CN", "en_US"):
        isolated_lang.set_language(language)
        editor._header.save_users_button.setFocus()
        form.scroll_area.verticalScrollBar().setValue(0)
        control.setText(invalid)

        result = save_users(editor, show_message=True)
        app.processEvents()

        assert not result.success
        assert [issue.path for issue in result.issues] == [(field,)]
        message = tr(message_key, field=tr(f"config.fields.users.{field}.label"))
        assert result.issues[0].message == message
        assert message in [label.text() for label in form.findChildren(BodyLabel) if label.isVisible()]
        assert QApplication.focusWidget() is control
        assert form.scroll_area.verticalScrollBar().value() > 0
        assert control.text() == invalid
        assert not const.USERS_CONFIG_FILE.exists()

        control.setText(valid)
        assert not editor.issues

    assert save_users(editor).success
    assert not editor.has_unsaved_changes()


def test_save_summarizes_errors_and_keeps_detail_on_focused_field(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    app, editor = config_editor
    fill_valid_user(editor, tmp_path)
    editor.user_detail_card.set_value(("selected_area",), "invalid")
    result = save_users(editor, show_message=True)
    app.processEvents()
    assert not result.success
    assert result.issues[0].path == ("selected_area",)
    bars = editor.findChildren(InfoBar)
    assert bars
    assert bars[-1].duration > 0
    assert bars[-1].contentLabel.text() == tr("config.errors.count", count=1)
    bars[-1].close()
    error = editor.user_detail_card._errors[("selected_area",)]
    assert error.isVisible()
    assert error.text() == result.issues[0].message
    assert QApplication.focusWidget() is editor.user_detail_card.adapters[("selected_area",)].control


def test_share_link_saves_coords(config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    control = cast("LineEdit", editor.user_detail_card.adapters[("template", "coords")].control)
    control.setText("https://wplace.live/?lat=0&lng=0")

    assert save_users(editor).success
    saved = json.loads(const.USERS_CONFIG_FILE.read_bytes())["users"][0]
    assert saved["template"]["coords"] == {"tlx": 1024, "tly": 1024, "pxx": 0, "pxy": 0}


def test_model_errors_preserve_drafts_and_allow_corrected_save(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    tmp_path: Path,
) -> None:
    app, editor = config_editor
    fill_valid_user(editor, tmp_path)
    form = editor.user_detail_card
    cases: tuple[tuple[FieldPath, str, str, ValidationErrorCode], ...] = (
        (("credentials", "token"), " \t ", "redacted-test-token", ValidationErrorCode.TOKEN_EMPTY),
        (("template", "coords"), "2048,0,0,0", "1,2,3,4", ValidationErrorCode.COORDS_TILE),
        (("template", "coords"), "1,2,1000,0", "1,2,3,4", ValidationErrorCode.COORDS_PIXEL),
        (("template", "coords"), "1,2,3", "1,2,3,4", ValidationErrorCode.COORDS_FORMAT),
    )
    for field, invalid, valid, code in cases:
        form.set_value(field, invalid)

        result = save_users(editor, show_message=True)
        app.processEvents()

        assert not result.success
        assert [issue.path for issue in result.issues] == [field]
        assert result.issues[0].message == tr(code.tr_key())
        visible_errors = [label.text() for label in form.findChildren(BodyLabel) if label.isVisible()]
        assert result.issues[0].message in visible_errors
        assert form.value(field) == invalid
        assert editor.has_unsaved_changes()
        assert not const.USERS_CONFIG_FILE.exists()
        assert not const.TEMPLATES_DIR.exists()

        form.set_value(field, valid)
        assert not editor.issues

    assert save_users(editor).success
    assert const.USERS_CONFIG_FILE.is_file()
    assert not editor.has_unsaved_changes()
