import json
import os
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import LiteralString, cast
from uuid import UUID, uuid4

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QEventLoop, QRect, Qt, QTimer
from PySide6.QtGui import QFocusEvent, QFont, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog
from qfluentwidgets import BodyLabel, ComboBox, InfoBar, LineEdit, MessageBoxBase, Theme, qconfig, setTheme

import app.gui.config.editor.workers as editor_workers_module
import app.gui.config.feedback as feedback_module
from app.config import UsersConfig
from app.const import assets
from app.gui.config.adapters import PurchaseAdapter
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.feedback import ErrorCheckBox
from app.gui.config.fields import GLOBAL_FIELD_BY_PATH, FieldGroup
from app.gui.config.form import ConfigForm
from app.gui.config.help_hint import HelpHintButton
from app.gui.config.persistence import SaveRequest, SaveResult
from app.gui.config.session import SaveSnapshot
from app.gui.config.template_preview import TemplatePreview
from app.gui.dialogs import ConfirmDialog
from app.i18n import Lang, tr
from app.schemas import PurchaseMaxChargeConfig
from app.schemas.fields import FieldPath


@pytest.fixture
def config_editor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[QApplication, ConfigEditorWidget]]:
    monkeypatch.setattr(UsersConfig, "_cache", None)
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    editor = ConfigEditorWidget(
        global_file=tmp_path / "global.json", users_file=tmp_path / "users.json", templates_dir=tmp_path / "templates"
    )
    editor.finish_pending_save()
    editor.add_user_btn.click()
    editor.session.accept_saved_users(editor.session.snapshot())
    editor.resize(960, 650)
    editor.show()
    app.processEvents()
    try:
        yield app, editor
    finally:
        editor.finish_pending_save()
        editor.close()
        editor.deleteLater()
        app.processEvents()


def _image(path: Path) -> None:
    image = QImage(20, 20, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.red)
    assert image.save(str(path))


def _valid_user(editor: ConfigEditorWidget, tmp_path: Path) -> Path:
    path = tmp_path / "source.png"
    _image(path)
    form = editor.user_detail_card
    form.set_value(("credentials", "token"), "redacted-test-token")
    form.set_value(("template", "coords"), "1,2,3,4")
    form.set_value(("_template_source",), str(path))
    return path


def _save(editor: ConfigEditorWidget, *, show_message: bool = False) -> SaveResult:
    results: list[SaveResult] = []
    loop = QEventLoop()
    timer = QTimer(loop)
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)

    def completed(result: SaveResult) -> None:
        results.append(result)
        loop.quit()

    editor.request_save(completed, show_message=show_message, scope="users")
    timer.start(10000)
    if not results:
        loop.exec()
    timer.stop()
    assert results, "Configuration save did not finish"
    return results[0]


def _wait_until(ready: Callable[[], bool]) -> None:
    for _ in range(250):
        if ready():
            return
        QTest.qWait(20)
    pytest.fail(f"Timed out waiting for {ready}")


def _reload(editor: ConfigEditorWidget) -> None:
    editor.reload_users_button.click()
    _wait_until(lambda: not editor.is_saving)


def _preview_image(preview: TemplatePreview) -> QImage:
    for _ in range(250):
        pixmap = preview.image.pixmap()
        if pixmap is not None and not pixmap.isNull():
            return pixmap.toImage()
        QTest.qWait(20)
    pytest.fail(preview.image.text())


def test_initial_validation_and_scoped_reload(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    app, source = config_editor
    _valid_user(source, tmp_path)
    assert _save(source).success
    source.global_file.write_text('{"proxy":"https://localhost:10809"}', encoding="utf-8")
    document = json.loads(source.users_file.read_bytes())
    document["users"][0]["min_paint_charges"] = 0
    source.users_file.write_text(json.dumps(document), encoding="utf-8")
    editor = ConfigEditorWidget(
        global_file=source.global_file, users_file=source.users_file, templates_dir=source.templates_dir
    )
    try:
        editor.finish_pending_save()
        editor.show()
        app.processEvents()
        assert not editor.has_unsaved_changes()
        assert {(issue.user_key, issue.path) for issue in editor.issues} == {
            (None, ("proxy",)),
            ("user-1", ("min_paint_charges",)),
        }
        item = editor.users_list.item(0)
        assert item.data(Qt.ItemDataRole.UserRole) == 1
        assert editor.global_button.toolTip() == tr("config.errors.count", count=1)
        assert item.toolTip() == tr("config.errors.count", count=1)
        assert editor.user_detail_card._errors[("min_paint_charges",)].isVisible()
        editor.global_file.write_text("{}", encoding="utf-8")
        editor.reload_from_disk("global")
        editor.finish_pending_save()
        assert [issue.path for issue in editor.issues] == [("min_paint_charges",)]
        assert editor.error_button.text() == tr("config.errors.locate")
        document["users"][0]["min_paint_charges"] = 30
        editor.users_file.write_text(json.dumps(document), encoding="utf-8")
        _reload(editor)
        assert not editor.error_summary.isVisible()
        assert not editor.has_unsaved_changes()
    finally:
        editor.finish_pending_save()
        editor.close()
        editor.deleteLater()
        app.processEvents()


def test_proxy_focus_out_and_save_share_feedback(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    app, editor = config_editor
    assert not editor.global_button.is_selected()
    editor.select_globals()
    assert editor.global_button.is_selected()
    form = editor.global_form
    control = cast("LineEdit", form.adapters[("proxy",)].control)
    control.setFocus()
    control.setText("https://localhost:10809")
    assert not editor.error_summary.isVisible()
    editor.save_global_button.setFocus()
    app.processEvents()
    error = form._errors[("proxy",)]
    assert error.isVisible()
    assert error.text() == tr("config.validation.proxy_https")
    assert error.sizeHint().height() == error.heightForWidth(error.width())
    assert error.height() == error.heightForWidth(error.width())
    assert control.isError()
    assert editor.global_button.toolTip() == tr("config.errors.count", count=1)
    assert editor.status_label.text() == tr("config.status.modified_invalid")
    before = editor.issues
    editor.request_save(scope="global", show_message=False)
    editor.finish_pending_save()
    assert editor.issues == before
    control.setText("localhost:99999")
    assert not control.isError()
    assert not editor.error_button.isVisible()
    assert not editor.global_button.toolTip()
    QApplication.sendEvent(control, QFocusEvent(QEvent.Type.FocusOut))
    assert error.text() == tr("config.validation.proxy_port")
    assert editor.global_button.toolTip() == tr("config.errors.count", count=1)
    control.clear()
    QApplication.sendEvent(control, QFocusEvent(QEvent.Type.FocusOut))
    assert not editor.error_summary.isVisible()
    assert not editor.global_button.toolTip()
    assert not editor.global_file.exists()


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
    _valid_user(editor, tmp_path)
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
    assert _save(editor).issues == before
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
    result = _save(editor)
    assert [issue.path for issue in result.issues] == [
        ("_template_source",),
        ("credentials", "token"),
        ("min_paint_charges",),
    ]
    form.set_value(("identifier",), "new-name")
    assert form._errors[("credentials", "token")].text() == tr("config.validation.token_empty")
    assert "old-name" not in form._errors[("credentials", "token")].text()
    assert not editor.users_file.exists()


def test_template_change_only_clears_overlap_error(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    original = _valid_user(editor, tmp_path)
    form = editor.user_detail_card
    form.set_value(("selected_area",), "20,0,1,1")
    form.set_value(("min_paint_charges",), "-1")
    assert {issue.path for issue in _save(editor).issues} == {("selected_area",), ("min_paint_charges",)}
    larger = tmp_path / "larger.png"
    image = QImage(30, 30, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.blue)
    assert image.save(str(larger))
    form.set_value(("_template_source",), str(larger))
    assert [issue.path for issue in editor.issues] == [("min_paint_charges",)]
    form.set_value(("min_paint_charges",), "30")
    assert _save(editor).success
    form.set_value(("selected_area",), "bad")
    assert not _save(editor).success
    form.set_value(("_template_source",), str(original))
    assert [issue.path for issue in editor.issues] == [("selected_area",)]


def test_boolean_repair_clears_control_warning(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    app, editor = config_editor
    editor.global_file.write_text('{"check_update":0}', encoding="utf-8")
    editor.reload_from_disk("global")
    editor.finish_pending_save()
    editor.select_globals()
    app.processEvents()
    control = editor.global_form.adapters[("check_update",)].control
    assert isinstance(control, ErrorCheckBox)
    assert control.text() == tr("config.value.invalid")
    assert control.is_error()
    error = editor.global_form._errors[("check_update",)]
    assert error.isVisible()
    line_height = error.heightForWidth(error.width())
    assert error.sizeHint().height() == line_height
    assert error.height() < line_height * 2
    control.click()
    assert not control.text()
    assert not control.is_error()
    assert not editor.issues


@pytest.mark.parametrize("accept", [False, True])
def test_color_replacement_warns_before_discarding_unknown_entries(
    config_editor: tuple[QApplication, ConfigEditorWidget], accept: bool
) -> None:
    _, editor = config_editor
    form = editor.user_detail_card
    path: FieldPath = ("preferred_colors",)
    form.set_value(path, ["unknown-color"])
    button = form.adapters[path].action_button
    assert button is not None
    warnings: list[str] = []

    def respond() -> None:
        dialog = editor.window().findChildren(MessageBoxBase)[-1]
        warnings.extend(label.text() for label in dialog.findChildren(BodyLabel) if label.isVisible())
        (dialog.yesButton if accept else dialog.cancelButton).click()

    QTimer.singleShot(0, respond)
    button.click()
    assert tr("config.colors.replace_invalid") in warnings
    assert form.value(path) == ([] if accept else ["unknown-color"])


def test_only_initial_load_prunes_templates(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    _valid_user(editor, tmp_path)
    assert _save(editor).success
    orphan = editor.templates_dir / f"{uuid4()}.png"
    _image(orphan)
    _reload(editor)
    assert orphan.exists()
    restarted = ConfigEditorWidget(
        global_file=editor.global_file, users_file=editor.users_file, templates_dir=editor.templates_dir
    )
    try:
        _wait_until(lambda: not restarted.is_saving)
        assert not orphan.exists()
    finally:
        restarted.finish_pending_save()
        restarted.deleteLater()


def test_browse_template_source_fills_only_empty_alias(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, editor = config_editor
    path = tmp_path / "chosen.png"
    _image(path)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args, **_kwargs: (str(path), ""))
    form = editor.user_detail_card
    source = form.adapters[("_template_source",)].control
    assert isinstance(source, LineEdit)
    assert source.isReadOnly()
    QTest.keyClicks(source, "manual.png")
    assert not source.text()
    button = form.adapters[("_template_source",)].action_button
    assert button is not None
    button.click()
    assert form.value(("_template_source",)) == str(path)
    assert ("template", "file_id") not in form.adapters
    assert not editor.session.users[0].fields[("template", "file_id")]
    assert form.value(("template", "alias")) == path.stem
    assert editor.session.users[0].fields[("template", "alias")] == path.stem
    replacement = tmp_path / "replacement.png"
    _image(replacement)
    form.set_value(("_template_source",), str(replacement))
    assert form.value(("template", "alias")) == path.stem
    form.set_value(("template", "alias"), "  ")
    form.set_value(("_template_source",), str(path))
    assert editor.session.users[0].fields[("template", "alias")] == path.stem


def test_template_preview_tracks_crop_alias_saved_image_and_user(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    app, editor = config_editor
    form = editor.user_detail_card
    preview = form.preview
    source = _valid_user(editor, tmp_path)
    form.set_value(("template", "alias"), "Red tile")
    form.set_value(("selected_area",), "16,18,12,10")
    form.scroll_area.ensureWidgetVisible(preview.toggle)
    app.processEvents()
    assert preview.image.isVisible()

    image = _preview_image(preview)
    assert image.width() == image.height() * 2
    assert image.pixelColor(0, 0).name() == "#ff0000"
    form.scroll_area.ensureWidgetVisible(preview.image)
    QTest.qWait(100)
    assert image.height() <= preview.image.height() <= 200
    rendered = editor.grab().toImage()
    center = preview.image.mapTo(editor, preview.image.rect().center())
    assert rendered.pixelColor(center * rendered.devicePixelRatio()).name() == "#ff0000"
    assert _save(editor).success
    source.unlink()
    saved = json.loads(editor.users_file.read_text(encoding="utf-8"))["users"][0]["template"]
    assert UUID(saved["file_id"]).version == 4
    assert saved["alias"] == "Red tile"
    _reload(editor)
    first = editor.session.users[0].key
    editor.select_user(first)
    assert not editor.has_unsaved_changes()
    assert form.value(("template", "alias")) == "Red tile"
    assert _preview_image(preview).pixelColor(0, 0).name() == "#ff0000"
    replacement = tmp_path / "blue.png"
    blue = QImage(20, 800, QImage.Format.Format_ARGB32)
    blue.fill(Qt.GlobalColor.blue)
    assert blue.save(str(replacement))
    clear = form.adapters[("_template_source",)].clear_button
    assert not clear.isEnabled()
    form.set_value(("_template_source",), str(replacement))
    assert _preview_image(preview).pixelColor(0, 0).name() == "#0000ff"
    QTest.mouseClick(clear, Qt.MouseButton.LeftButton)
    assert not clear.isEnabled()
    assert not editor.has_unsaved_changes()
    assert _preview_image(preview).pixelColor(0, 0).name() == "#ff0000"
    form.set_value(("_template_source",), str(replacement))
    form.set_value(("selected_area",), "")
    assert form.value(("template", "alias")) == "Red tile"
    assert _preview_image(preview).pixelColor(0, 0).name() == "#0000ff"
    assert preview.image.height() <= 200
    form.set_value(("selected_area",), "20,0,1,1")
    _wait_until(lambda: preview.image.text() == tr("config.template_preview.outside"))
    editor.select_user(editor.session.add_user().key)
    assert not form.value(("template", "alias"))
    assert preview.image.text() == tr("config.template_preview.empty")
    QTest.mouseClick(preview.toggle, Qt.MouseButton.LeftButton)
    assert not preview.image.isVisible()


def test_nondefault_paint_mode_survives_switch_save_and_reload(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    _, editor = config_editor
    source = _valid_user(editor, tmp_path)
    first = editor.session.users[0].key
    mode = cast("ComboBox", editor.user_detail_card.adapters[("paint_input_mode",)].control)
    mode.setCurrentIndex(2)
    second = editor.session.add_user()
    editor.select_user(second.key)
    _valid_user(editor, tmp_path)
    editor.select_user(first)
    assert editor.user_detail_card.value(("paint_input_mode",)) == "space_drag_retrace"
    assert _save(editor).success
    assert not editor.has_unsaved_changes()
    assert editor.user_detail_card.value(("_template_source",)) == ""
    source.unlink()
    assert _save(editor).success
    payload = json.loads(editor.users_file.read_text(encoding="utf-8"))
    assert payload["users"][0]["paint_input_mode"] == "space_drag_retrace"
    _reload(editor)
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
    before = editor.session.snapshot()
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


@pytest.mark.parametrize("language", ["zh_CN", "en_US"])
@pytest.mark.parametrize("invalid", ["-1", "not-a-number"])
@pytest.mark.parametrize(
    ("mode_index", "field"),
    [(1, "target_max"), (1, "retain_droplets"), (2, "retain_droplets")],
)
def test_purchase_parameters_focus_invalid_child_then_save_zero(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    invalid: str,
    mode_index: int,
    field: LiteralString,
) -> None:
    app, editor = config_editor
    monkeypatch.setattr(Lang, "_current_language", language)
    _valid_user(editor, tmp_path)
    purchase = cast("PurchaseAdapter", editor.user_detail_card.adapters[("auto_purchase",)])
    purchase.mode.setCurrentIndex(mode_index)
    control = purchase.target if field == "target_max" else purchase.retain
    control.setText(invalid)

    result = _save(editor, show_message=True)
    app.processEvents()

    assert not result.success
    assert [issue.path for issue in result.issues] == [("auto_purchase", field)]
    issue = result.issues[0]
    label = tr(f"config.fields.users.auto_purchase.{field}.label")
    key = "nonnegative_integer" if invalid == "-1" else "integer_required"
    assert issue.message == tr("config.validation." + key, field=label)
    visible_errors = [label.text() for label in editor.user_detail_card.findChildren(BodyLabel) if label.isVisible()]
    assert issue.message in visible_errors
    assert control.text() == invalid
    assert QApplication.focusWidget() is control
    assert editor.has_unsaved_changes()
    assert not editor.users_file.exists()

    control.setText("0")
    assert not editor.issues
    assert _save(editor).success
    payload = json.loads(editor.users_file.read_text(encoding="utf-8"))
    saved = payload["users"][0]["auto_purchase"]
    assert saved[field] == 0
    assert not editor.has_unsaved_changes()


@pytest.mark.parametrize(
    ("path", "corrected"),
    [(("identifier",), "repaired-user"), (("template", "coords"), "1,2,3,4")],
)
def test_loaded_user_missing_required_field_blocks_save_until_corrected(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, path: FieldPath, corrected: str
) -> None:
    app, editor = config_editor
    _valid_user(editor, tmp_path)
    assert _save(editor).success
    raw = json.loads(editor.users_file.read_text(encoding="utf-8"))
    parent = raw["users"][0]
    for part in path[:-1]:
        parent = parent[part]
    del parent[path[-1]]
    original = json.dumps(raw)
    editor.users_file.write_text(original, encoding="utf-8")
    _reload(editor)
    form = editor.user_detail_card
    control = cast("LineEdit", form.adapters[path].control)
    assert control.text() == ""
    assert not editor.has_unsaved_changes()

    result = _save(editor, show_message=True)
    app.processEvents()

    assert not result.success
    assert [issue.path for issue in result.issues] == [path]
    assert result.issues[0].message in [label.text() for label in form.findChildren(BodyLabel) if label.isVisible()]
    assert QApplication.focusWidget() is control
    assert editor.users_file.read_text(encoding="utf-8") == original

    control.setText(corrected)
    assert _save(editor).success
    saved = UsersConfig.model_validate_json(editor.users_file.read_text(encoding="utf-8")).users[0]
    if path == ("identifier",):
        assert saved.identifier == corrected
    else:
        assert saved.template.coords.as_tuple() == (1, 2, 3, 4)
    assert not editor.has_unsaved_changes()


@pytest.mark.parametrize("target", [None, 0, 450])
def test_unchanged_purchase_target_survives_save_and_reload(
    config_editor: tuple[QApplication, ConfigEditorWidget], target: int | None
) -> None:
    _, editor = config_editor
    editor.templates_dir.mkdir()
    _image(editor.templates_dir / "template.png")
    raw = {
        "browser": "chromium",
        "users": [
            {
                "identifier": "purchase-user",
                "credentials": {"token": "redacted-test-token"},
                "template": {"file_id": "template", "coords": {"tlx": 1, "tly": 2, "pxx": 3, "pxy": 4}},
                "auto_purchase": {"type": "max_charges", "target_max": target, "retain_droplets": 0},
            },
        ],
    }
    editor.users_file.write_text(json.dumps(raw), encoding="utf-8")
    _reload(editor)
    purchase = cast("PurchaseAdapter", editor.user_detail_card.adapters[("auto_purchase",)])
    expected_text = "" if target is None else str(target)
    assert purchase.target.text() == expected_text
    assert not editor.has_unsaved_changes()

    assert _save(editor).success

    saved = UsersConfig.model_validate_json(editor.users_file.read_text(encoding="utf-8"))
    assert isinstance(saved.users[0].auto_purchase, PurchaseMaxChargeConfig)
    assert saved.users[0].auto_purchase.target_max == target
    assert not editor.has_unsaved_changes()
    _reload(editor)
    assert purchase.target.text() == expected_text
    assert not editor.has_unsaved_changes()


def test_next_purchase_error_focuses_each_invalid_parameter(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    app, editor = config_editor
    _valid_user(editor, tmp_path)
    purchase = cast("PurchaseAdapter", editor.user_detail_card.adapters[("auto_purchase",)])
    purchase.mode.setCurrentIndex(1)
    purchase.target.setText("-1")
    purchase.retain.setText("-2")

    result = _save(editor, show_message=True)
    app.processEvents()

    assert [issue.path for issue in result.issues] == [
        ("auto_purchase", "target_max"),
        ("auto_purchase", "retain_droplets"),
    ]
    assert QApplication.focusWidget() is purchase.target
    form = editor.user_detail_card
    _preview_image(form.preview)
    app.processEvents()
    viewport = form.scroll_area.viewport()
    for widget in (purchase.target, form._errors[("auto_purchase", "target_max")]):
        assert viewport.rect().contains(widget.rect().translated(widget.mapTo(viewport, widget.rect().topLeft())))
    assert editor.error_button.text() == tr("config.errors.next")
    assert editor.status_label.text() == tr("config.status.modified_invalid")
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


@pytest.mark.parametrize("language", ["zh_CN", "en_US"])
def test_negative_area_reports_origin_error(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    language: str,
) -> None:
    _, editor = config_editor
    monkeypatch.setattr(Lang, "_current_language", language)
    _valid_user(editor, tmp_path)
    editor.user_detail_card.set_value(("selected_area",), "-1,0,10,10")
    assert editor.user_detail_card.preview.image.text() == tr("config.validation.selected_area_origin")
    result = _save(editor)
    assert result.error == tr("config.validation.selected_area_origin")
    assert not editor.users_file.exists()


@pytest.mark.parametrize("language", ["zh_CN", "en_US"])
@pytest.mark.parametrize(
    ("field", "invalid", "valid", "message_key"),
    [
        ("min_paint_charges", "0", "30", "positive_integer"),
        ("max_paint_charges", "0", "30", "positive_integer"),
        ("max_paint_charges", "10", "30", "max_charges_too_low"),
    ],
)
def test_charge_errors_focus_field_and_allow_corrected_save(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    field: LiteralString,
    invalid: str,
    valid: str,
    message_key: LiteralString,
) -> None:
    app, editor = config_editor
    monkeypatch.setattr(Lang, "_current_language", language)
    _valid_user(editor, tmp_path)
    form = editor.user_detail_card
    control = cast("LineEdit", form.adapters[(field,)].control)
    control.setText(invalid)

    result = _save(editor, show_message=True)
    app.processEvents()

    assert not result.success
    assert [issue.path for issue in result.issues] == [(field,)]
    message = tr(
        "config.validation." + message_key,
        field=tr(f"config.fields.users.{field}.label"),
    )
    assert result.issues[0].message == message
    assert message in [label.text() for label in form.findChildren(BodyLabel) if label.isVisible()]
    assert QApplication.focusWidget() is control
    assert form.scroll_area.verticalScrollBar().value() > 0
    assert control.text() == invalid
    assert not editor.users_file.exists()

    control.setText(valid)
    assert not editor.issues
    assert _save(editor).success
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
    editor.remove_user_btn.click()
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
        _valid_user(editor, tmp_path)
        editor.user_detail_card.set_value(("identifier",), "duplicate")
    other = editor.session.add_user()
    editor.select_user(other.key)
    _valid_user(editor, tmp_path)
    editor.user_detail_card.set_value(("identifier",), "")
    editor.user_detail_card.set_value(("selected_area",), "invalid")

    result = _save(editor)
    assert not result.success
    other_issues = tuple(issue for issue in result.issues if issue.user_key == other.key)
    assert {issue.path for issue in other_issues} == {("identifier",), ("selected_area",)}

    editor.select_user(keys[0])
    if action == "rename":
        editor.user_detail_card.set_value(("identifier",), "renamed")
    else:
        monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
        editor.remove_user_btn.click()
    app.processEvents()

    expected_conflicts = set(keys[1:]) if count > 2 else set()
    assert {issue.user_key for issue in editor.issues if issue.user_key in keys} == expected_conflicts
    assert tuple(issue for issue in editor.issues if issue.user_key == other.key) == other_issues
    for index, user in enumerate(editor.session.users):
        item = editor.users_list.item(index)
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
    assert _save(editor).success
    assert not editor.has_unsaved_changes()


def test_unknown_enum_is_preserved_and_reported(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    _, editor = config_editor
    editor.users_file.write_text(json.dumps({"users": [{"paint_input_mode": "future-mode"}]}), encoding="utf-8")
    _reload(editor)
    form = editor.user_detail_card
    assert form.value(("paint_input_mode",)) == "future-mode"
    result = _save(editor)
    assert not result.success
    assert any(issue.path == ("paint_input_mode",) for issue in result.issues)
    assert form.value(("paint_input_mode",)) == "future-mode"


@pytest.mark.parametrize(("show_message", "with_callback"), [(False, True), (True, False)])
def test_corrupt_config_is_read_only_until_reload(
    config_editor: tuple[QApplication, ConfigEditorWidget], show_message: bool, with_callback: bool
) -> None:
    app, editor = config_editor
    editor.users_file.write_text("{", encoding="utf-8")
    _reload(editor)
    assert editor.global_form.isEnabled()
    assert not editor.user_detail_card.isEnabled()
    finished: list[SaveResult] = []
    callbacks: list[SaveResult] = []
    editor.save_finished.connect(finished.append)
    editor.request_save(callbacks.append if with_callback else None, show_message=show_message, scope="users")
    app.processEvents()
    assert len(finished) == 1
    assert not finished[0].success
    assert finished[0].error == tr("config.load.read_failed", path=editor.users_file)
    assert callbacks == (finished if with_callback else [])
    assert not editor.is_saving
    bars = editor.findChildren(InfoBar)
    assert bool(bars) is show_message
    if show_message:
        assert bars[-1].duration < 0
    assert editor.users_file.read_text(encoding="utf-8") == "{"
    editor.users_file.unlink()
    _reload(editor)
    assert editor.editing_host.isEnabled()


def test_save_summarizes_errors_and_keeps_detail_on_focused_field(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path
) -> None:
    app, editor = config_editor
    _valid_user(editor, tmp_path)
    editor.user_detail_card.set_value(("selected_area",), "invalid")
    result = _save(editor, show_message=True)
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
    assert error.text() == result.error
    assert QApplication.focusWidget() is editor.user_detail_card.adapters[("selected_area",)].control


@pytest.mark.parametrize(
    ("field", "invalid", "valid", "message_key"),
    [
        (("credentials", "token"), " \t ", "redacted-test-token", "config.validation.token_empty"),
        (("template", "coords"), "2048,0,0,0", "1,2,3,4", "config.validation.coords_tile"),
        (("template", "coords"), "1,2,1000,0", "1,2,3,4", "config.validation.coords_pixel"),
        (("template", "coords"), "1,2,3", "1,2,3,4", "config.validation.coords_format"),
    ],
)
def test_model_errors_preserve_drafts_and_allow_corrected_save(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    tmp_path: Path,
    field: FieldPath,
    invalid: str,
    valid: str,
    message_key: LiteralString,
) -> None:
    app, editor = config_editor
    _valid_user(editor, tmp_path)
    form = editor.user_detail_card
    form.set_value(field, invalid)

    result = _save(editor, show_message=True)
    app.processEvents()

    assert not result.success
    assert [issue.path for issue in result.issues] == [field]
    assert result.issues[0].message == tr(message_key)
    visible_errors = [label.text() for label in form.findChildren(BodyLabel) if label.isVisible()]
    assert result.issues[0].message in visible_errors
    assert form.value(field) == invalid
    assert editor.has_unsaved_changes()
    assert not editor.users_file.exists()
    assert not (tmp_path / "templates").exists()

    form.set_value(field, valid)
    assert _save(editor).success
    assert editor.users_file.is_file()
    assert not editor.has_unsaved_changes()


@pytest.mark.parametrize(("show_message", "with_callback"), [(False, True), (True, False)])
def test_save_keeps_event_loop_responsive_and_rejects_duplicate_request(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    show_message: bool,
    with_callback: bool,
) -> None:
    _, editor = config_editor
    _valid_user(editor, tmp_path)
    entered, release = threading.Event(), threading.Event()
    real_save = editor_workers_module.save_session

    def held_save(
        session: SaveSnapshot,
        *,
        global_file: Path,
        users_file: Path,
        templates_dir: Path,
        request: SaveRequest,
    ) -> SaveResult:
        entered.set()
        assert release.wait(5)
        return real_save(
            session, global_file=global_file, users_file=users_file, templates_dir=templates_dir, request=request
        )

    monkeypatch.setattr(editor_workers_module, "save_session", held_save)
    results: list[SaveResult] = []
    ticks: list[bool] = []
    finished: list[SaveResult] = []
    editor.save_finished.connect(finished.append)
    try:
        editor.request_save(results.append, show_message=False)
        assert entered.wait(5)
        active_thread = editor._thread
        QTimer.singleShot(0, lambda: ticks.append(True))
        QTest.qWait(10)
        assert ticks == [True]
        assert not editor.reload_global_button.isEnabled()
        assert not editor.reload_users_button.isEnabled()
        assert not editor.editing_host.isEnabled()
        duplicate: list[SaveResult] = []
        editor.request_save(duplicate.append if with_callback else None, show_message=show_message)
        assert len(finished) == 1
        assert not finished[0].success
        assert finished[0].error == tr("config.save.busy")
        assert duplicate == (finished if with_callback else [])
        assert editor._thread is active_thread
        assert editor.is_saving
        assert not editor.reload_global_button.isEnabled()
        assert not editor.reload_users_button.isEnabled()
        assert not editor.editing_host.isEnabled()
        assert bool(editor.findChildren(InfoBar)) is show_message
        assert not results
    finally:
        release.set()
        editor.finish_pending_save()
    assert len(results) == 1
    assert results[0].success
    assert len(finished) == 2
    assert finished[1] == results[0]
    assert editor.editing_host.isEnabled()


@pytest.mark.parametrize("fallback", [True, False])
def test_optional_field_text_uses_fallback_or_stays_absent(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch, fallback: bool
) -> None:
    app, editor = config_editor
    spec = GLOBAL_FIELD_BY_PATH[("proxy",)]
    tables = {
        code: json.loads((assets.locales / f"{code}.json").read_text(encoding="utf-8")) for code in ("zh_CN", "en_US")
    }
    for key in (spec.help_key, spec.placeholder_key):
        tables["en_US"].pop(key)
        if not fallback:
            tables["zh_CN"].pop(key)
    monkeypatch.setattr(Lang, "_current_language", "en_US")
    monkeypatch.setattr(Lang, "_translations", tables)
    form = ConfigForm({FieldGroup.NETWORK: (spec,)}, editor)
    try:
        control = cast("LineEdit", form.adapters[spec.path].control)
        assert control.placeholderText() == (tables["zh_CN"][spec.placeholder_key] if fallback else "")
        hints = form.findChildren(HelpHintButton)
        assert [hint.help_key for hint in hints] == ([spec.help_key] if fallback else [])
        if fallback:
            assert hints[0].accessibleDescription() == tables["zh_CN"][spec.help_key]
    finally:
        form.deleteLater()
        app.processEvents()


def test_nullable_text_default_stays_valid_before_and_after_editing(
    config_editor: tuple[QApplication, ConfigEditorWidget],
) -> None:
    app, editor = config_editor
    spec = replace(GLOBAL_FIELD_BY_PATH[("proxy",)], _default=None)
    form = ConfigForm({FieldGroup.NETWORK: (spec,)}, editor)
    try:
        form.bind({spec.path: spec.default})
        form.show()
        app.processEvents()
        control = cast("LineEdit", form.adapters[spec.path].control)
        assert control.isVisible()
        assert control.text() == ""
        assert form.value(spec.path) is None

        def check_value(expected: str | None) -> None:
            QApplication.sendEvent(control, QFocusEvent(QEvent.Type.FocusOut))
            assert form._errors[spec.path].isHidden()
            assert spec.to_config(form.value(spec.path)) == expected

        check_value(None)
        for raw, expected in [("edited", "edited"), ("", None), ("   ", None)]:
            control.setText(raw)
            check_value(expected)

        form.bind({spec.path: spec.to_draft(None)})
        assert form.value(spec.path) == ""
        check_value(None)
    finally:
        form.deleteLater()
        app.processEvents()


def test_migration_keeps_editor_responsive(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    source = _valid_user(editor, tmp_path)
    assert _save(editor).success
    document = json.loads(editor.users_file.read_text("utf-8"))
    template = document["users"][0]["template"]
    original_id = template["file_id"]
    legacy = editor.templates_dir / "old.png"
    (editor.templates_dir / f"{original_id}.png").rename(legacy)
    template["file_id"] = "old"
    editor.users_file.write_text(json.dumps(document), encoding="utf-8")
    entered, release = threading.Event(), threading.Event()
    read = Path.read_bytes

    def held_read(path: Path) -> bytes:
        if path == legacy:
            entered.set()
            assert release.wait(5)
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", held_read)
    try:
        editor.reload_users_button.click()
        assert entered.wait(5)
        ticks = []
        QTimer.singleShot(0, lambda: ticks.append(True))
        _wait_until(lambda: bool(ticks))
        assert not editor.reload_global_button.isEnabled()
        assert not editor.reload_users_button.isEnabled()
        assert not editor.editing_host.isEnabled()
        results: list[SaveResult] = []
        editor.request_save(results.append, show_message=False)
        assert results[0].error == tr("config.save.busy")
    finally:
        release.set()
    _wait_until(lambda: not editor.is_saving)
    assert editor.editing_host.isEnabled()
    file_id = editor.session.users[0].fields[("template", "file_id")]
    assert isinstance(file_id, str)
    assert UUID(file_id).version == 4
    assert file_id != original_id
    assert (editor.templates_dir / f"{file_id}.png").read_bytes() == source.read_bytes()


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_preview_rejects_nonregular_files(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _, editor = config_editor
    path = tmp_path / "invalid.png"
    if kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO unavailable")
        os.mkfifo(path)
    else:
        path.mkdir()
    reads = []
    read = Path.read_bytes

    def guarded_read(candidate: Path) -> bytes:
        if candidate == path:
            reads.append(candidate)
            return b""
        return read(candidate)

    monkeypatch.setattr(Path, "read_bytes", guarded_read)
    preview = editor.user_detail_card.preview
    preview.set_source(path, None)
    _wait_until(lambda: preview.image.text() == tr("config.save.template_read_failed"))
    assert not reads


def test_preview_coalesces_pending_images(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    preview = editor.user_detail_card.preview
    paths = [tmp_path / f"{index}.png" for index in range(3)]
    for path in paths:
        _image(path)
    entered, release = threading.Event(), threading.Event()
    reads = []
    read = Path.read_bytes

    def held_read(path: Path) -> bytes:
        if path in paths:
            reads.append(path)
            if path == paths[0]:
                entered.set()
                assert release.wait(5)
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", held_read)
    try:
        for index, path in enumerate(paths):
            preview.set_source(path, None if index == 0 else (0, 0, 10, 5))
            # Deliver each debounce timeout while the first read is still blocked.
            preview._timer.stop()
            preview._timer.timeout.emit()
            if index == 0:
                assert entered.wait(5)
    finally:
        release.set()
    image = _preview_image(preview)
    assert image.width() == image.height() * 2
    assert reads == [paths[0], paths[-1]]


def test_save_settings_with_incomplete_user(config_editor: tuple[QApplication, ConfigEditorWidget]) -> None:
    _, editor = config_editor
    editor.user_detail_card.set_value(("identifier",), "unfinished")
    editor.select_globals()
    editor.global_form.set_value(("check_update",), False)
    editor.save_global_button.click()
    _wait_until(lambda: not editor.is_saving)
    assert not json.loads(editor.global_file.read_bytes())["check_update"]
    assert not editor.users_file.exists()
    assert editor.session.has_users_changes()
    assert not editor.session.has_global_changes()
    editor.session.remove_user("user-1")
    editor.save_users_button.click()
    _wait_until(lambda: not editor.is_saving)
    assert json.loads(editor.users_file.read_bytes())["users"] == []
    results: list[SaveResult] = []
    editor.request_save(results.append, scope="start", show_message=False)
    _wait_until(lambda: bool(results))
    assert results[0].error == tr("config.save.no_users")
    assert not editor.global_button.toolTip()
    assert editor.global_button._count == 0


def test_long_user_identifier_keeps_error_badge_in_viewport(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, editor = config_editor
    assert editor.users_list.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert editor.users_list.textElideMode() == Qt.TextElideMode.ElideRight
    editor.user_detail_card.set_value(("identifier",), "very_long_user_identifier_" * 4)
    editor.user_detail_card.set_value(("min_paint_charges",), "bad")
    QApplication.sendEvent(
        editor.user_detail_card.adapters[("min_paint_charges",)].control,
        QFocusEvent(QEvent.Type.FocusOut),
    )
    app.processEvents()
    painted: list[tuple[int, int]] = []
    paint_count = feedback_module._paint_count

    def record(painter: QPainter, rect: QRect, count: int) -> None:
        painted.append((rect.right(), count))
        paint_count(painter, rect, count)

    monkeypatch.setattr(feedback_module, "_paint_count", record)
    editor.users_list.grab()
    assert painted
    assert all(count == 1 and right <= editor.users_list.viewport().rect().right() for right, count in painted)


@pytest.mark.parametrize("global_section", [True, False])
def test_reload_discards_only_confirmed_section(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, global_section: bool
) -> None:
    _, editor = config_editor
    _valid_user(editor, tmp_path)
    assert _save(editor).success
    editor.global_form.set_value(("check_update",), False)
    editor.user_detail_card.set_value(("identifier",), "draft")
    button = editor.reload_global_button if global_section else editor.reload_users_button
    assert button.isVisible()
    assert button.isEnabled()
    for accept in (False, True):

        def respond(choice: bool = accept) -> None:
            dialog = QApplication.activeModalWidget()
            assert isinstance(dialog, ConfirmDialog)
            (dialog.yes_button if choice else dialog.no_button).click()

        QTimer.singleShot(0, respond)
        button.click()
        _wait_until(lambda: not editor.is_saving)
        if not accept:
            assert editor.session.has_users_changes()
            assert editor.session.has_global_changes()
    assert editor.global_form.value(("check_update",)) is global_section
    assert editor.user_detail_card.value(("identifier",)) == ("draft" if global_section else "user-1")
    assert editor.session.has_users_changes() is global_section
    assert editor.session.has_global_changes() is not global_section


def test_config_editor_preserves_label_styles_across_theme_switches(
    config_editor: tuple[QApplication, ConfigEditorWidget],
) -> None:
    app, editor = config_editor
    previous_theme = qconfig.themeMode.value
    try:
        editor.set_runtime_active(True)
        setTheme(Theme.DARK)
        app.processEvents()
        assert "#ff9ca3af" in editor._sidebar.users_section_label.styleSheet().lower()
        assert editor._sidebar.users_section_label.font().weight() == QFont.Weight.DemiBold
        assert "#ffd1d5db" in editor.status_label.styleSheet().lower()
        assert editor.status_label.font().weight() == QFont.Weight.DemiBold
        assert "#fffde68a" in editor._runtime_banner.label.styleSheet().lower()

        setTheme(Theme.LIGHT)
        app.processEvents()
        assert "#ff6b7280" in editor._sidebar.users_section_label.styleSheet().lower()
        assert "#ff4b5563" in editor.status_label.styleSheet().lower()
        assert "#ff78350f" in editor._runtime_banner.label.styleSheet().lower()
    finally:
        setTheme(previous_theme)
        app.processEvents()


def test_global_settings_button_paints_focus_and_pressed_states(
    config_editor: tuple[QApplication, ConfigEditorWidget],
) -> None:
    app, editor = config_editor
    button = editor.global_button
    button.set_selected(False)
    button.clearFocus()
    button.setDown(False)
    app.processEvents()
    idle_unselected = button.grab().toImage()

    button.setFocus()
    app.processEvents()
    focused_unselected = button.grab().toImage()
    assert focused_unselected != idle_unselected

    button.clearFocus()
    button.set_selected(True)
    app.processEvents()
    idle_selected = button.grab().toImage()

    button.setDown(True)
    app.processEvents()
    pressed_selected = button.grab().toImage()
    assert pressed_selected != idle_selected
    button.setDown(False)
