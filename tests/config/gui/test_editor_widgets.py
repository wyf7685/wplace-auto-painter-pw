import json
from dataclasses import replace
from typing import cast

import pytest
from PySide6.QtCore import QEvent, QRect, Qt, QTimer
from PySide6.QtGui import QFocusEvent, QFont, QPainter
from PySide6.QtWidgets import QApplication
from qfluentwidgets import BodyLabel, ComboBox, LineEdit, MessageBoxBase, Theme, qconfig, setTheme

import app.gui.config.feedback as feedback_module
from app.const import assets
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.fields import GLOBAL_FIELD_BY_PATH, FieldGroup
from app.gui.config.form import ConfigForm
from app.gui.config.help_hint import HelpHintButton
from app.i18n import Lang, lang, tr
from app.schemas.fields import FieldPath, RawValue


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


def test_retranslate_preserves_unknown_purchase_and_updates_preview_error(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    form = editor.user_detail_card
    path: FieldPath = ("auto_purchase",)
    draft: RawValue = {"type": "future", "target_max": 123, "retain_droplets": None}
    form.set_value(path, draft)
    form.set_value(("selected_area",), "invalid")
    mode = form.adapters[path].control
    assert isinstance(mode, ComboBox)
    changes: list[FieldPath] = []
    form.field_changed.connect(lambda path, _value: changes.append(path))
    code = lang.get_language()
    translations = dict(Lang._translations[code])
    translations["config.value.unknown"] = "Unknown mode: {value}"
    translations["config.validation.selected_area_format"] = "Malformed area"
    monkeypatch.setitem(Lang._translations, code, translations)

    form.retranslate()

    assert mode.text() == "Unknown mode: future"
    assert form.value(path) == draft
    assert form.preview.image.text() == "Malformed area"
    assert changes == []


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
