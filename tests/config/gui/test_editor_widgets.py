import json
from dataclasses import replace
from typing import cast

import pytest
from PySide6.QtCore import QEvent, QRect, Qt, QTimer
from PySide6.QtGui import QFocusEvent, QFont, QPainter
from PySide6.QtWidgets import QApplication
from qfluentwidgets import BodyLabel, CheckBox, ComboBox, LineEdit, MessageBoxBase, TextEdit, Theme, qconfig, setTheme

import app.gui.config.editor.navigation as navigation_module
from app.const import assets
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.fields import GLOBAL_FIELD_BY_PATH, USER_FIELD_BY_PATH, FieldGroup
from app.gui.config.forms import ConfigForm
from app.gui.config.forms.adapters import AreaAdapter, ColorsAdapter, FieldAdapter, SourceAdapter
from app.gui.config.help_hint import HelpHintButton
from app.i18n import Lang, tr
from app.schemas.fields import FieldKind, FieldPath, RawValue


def test_all_field_kinds_preserve_drafts_on_bind_and_retranslation(
    config_editor: tuple[QApplication, ConfigEditorWidget],
) -> None:
    _, editor = config_editor
    specs = {spec.kind: spec for spec in (*GLOBAL_FIELD_BY_PATH.values(), *USER_FIELD_BY_PATH.values())}
    for kind in FieldKind:
        spec = specs[kind]
        adapter = FieldAdapter.of(spec, editor)
        changes: list[RawValue] = []
        adapter.changed.connect(changes.append)
        adapter.set_value(spec.default)
        adapter.retranslate()
        assert adapter.value() == spec.default, kind
        assert changes == [], kind


def test_template_buttons_follow_language(
    config_editor: tuple[QApplication, ConfigEditorWidget], isolated_lang: Lang
) -> None:
    _, editor = config_editor
    source = editor.user_detail_card.adapters[("_template_source",)]
    area = editor.user_detail_card.adapters[("selected_area",)]
    assert isinstance(source, SourceAdapter)
    assert isinstance(area, AreaAdapter)

    def check_labels() -> None:
        assert source.action_button.text() == tr("config.template_source.browse")
        assert source.clear_button.text() == tr("config.template_source.clear")
        assert area.action_button.text() == tr("config.selected_area.edit")

    check_labels()
    isolated_lang.set_language("en_US" if isolated_lang.get_language() != "en_US" else "zh_CN")
    editor.retranslate()
    check_labels()


@pytest.mark.parametrize("invalid", [None, "invalid"])
def test_invalid_boolean_survives_reload_until_toggled(
    config_editor: tuple[QApplication, ConfigEditorWidget], isolated_lang: Lang, invalid: RawValue
) -> None:
    _, editor = config_editor
    adapter = FieldAdapter.of(GLOBAL_FIELD_BY_PATH[("check_update",)], editor)
    checkbox = adapter.control
    assert isinstance(checkbox, CheckBox)
    changes: list[RawValue] = []
    adapter.changed.connect(changes.append)
    assert checkbox.text() == ""
    adapter.retranslate()
    assert checkbox.text() == ""
    adapter.set_value(True)
    adapter.set_value(invalid)
    assert checkbox.text() == tr("config.value.invalid")
    isolated_lang.set_language("en_US" if isolated_lang.get_language() != "en_US" else "zh_CN")
    adapter.retranslate()
    assert not checkbox.isChecked()
    assert checkbox.text() == tr("config.value.invalid")
    assert adapter.value() == invalid
    assert changes == []

    checkbox.click()
    assert checkbox.text() == ""
    assert adapter.value() is True
    assert changes == [True]
    adapter.set_value(invalid)
    adapter.set_value(False)
    assert checkbox.text() == ""
    assert adapter.value() is False
    assert changes == [True]


def test_unknown_choice_survives_retranslation_until_selected(
    config_editor: tuple[QApplication, ConfigEditorWidget], isolated_lang: Lang
) -> None:
    _, editor = config_editor
    spec = next(spec for spec in GLOBAL_FIELD_BY_PATH.values() if spec.kind == FieldKind.ENUM)
    adapter = FieldAdapter.of(spec, editor)
    combo = adapter.control
    assert isinstance(combo, ComboBox)
    changes: list[RawValue] = []
    adapter.changed.connect(changes.append)
    adapter.set_value(spec.choices[0])
    adapter.set_value("future")
    isolated_lang.set_language("en_US" if isolated_lang.get_language() != "en_US" else "zh_CN")
    adapter.retranslate()
    assert combo.text() == tr("config.value.unknown", value="future")
    assert adapter.value() == "future"
    assert changes == []

    combo.setCurrentIndex(0)
    assert combo.text() == tr(spec.choice_labels[0])
    assert adapter.value() == spec.choices[0]
    assert changes == [spec.choices[0]]


@pytest.mark.parametrize("kind", [FieldKind.INT, FieldKind.MULTILINE])
def test_text_controls_keep_non_text_drafts_until_edited(
    config_editor: tuple[QApplication, ConfigEditorWidget], kind: FieldKind
) -> None:
    _, editor = config_editor
    adapter = FieldAdapter.of(replace(GLOBAL_FIELD_BY_PATH[("proxy",)], kind=kind), editor)
    changes: list[RawValue] = []
    adapter.changed.connect(changes.append)
    adapter.set_value(42)
    adapter.retranslate()
    assert adapter.value() == 42
    assert changes == []

    control = adapter.control
    if kind == FieldKind.MULTILINE:
        assert isinstance(control, TextEdit)
        assert control.toPlainText() == "42"
        edited = "first\nsecond"
        control.setPlainText(edited)
    else:
        assert isinstance(control, LineEdit)
        assert control.text() == "42"
        edited = "0042"
        control.setText(edited)
    assert adapter.value() == edited
    assert changes == [edited]


@pytest.mark.parametrize("accept", [False, True])
def test_color_replacement_warns_before_discarding_unknown_entries(
    config_editor: tuple[QApplication, ConfigEditorWidget], accept: bool
) -> None:
    _, editor = config_editor
    form = editor.user_detail_card
    path: FieldPath = ("preferred_colors",)
    form.set_value(path, ["unknown-color"])
    adapter = form.adapters[path]
    assert isinstance(adapter, ColorsAdapter)
    warnings: list[str] = []

    def respond() -> None:
        dialog = editor.window().findChildren(MessageBoxBase)[-1]
        warnings.extend(label.text() for label in dialog.findChildren(BodyLabel) if label.isVisible())
        (dialog.yesButton if accept else dialog.cancelButton).click()

    QTimer.singleShot(0, respond)
    adapter.action_button.click()
    assert tr("config.colors.replace_invalid") in warnings
    assert form.value(path) == ([] if accept else ["unknown-color"])


@pytest.mark.parametrize("fallback", [True, False])
def test_optional_field_text_uses_fallback_or_stays_absent(
    config_editor: tuple[QApplication, ConfigEditorWidget],
    monkeypatch: pytest.MonkeyPatch,
    isolated_lang: Lang,
    fallback: bool,
) -> None:
    app, editor = config_editor
    spec = GLOBAL_FIELD_BY_PATH[("proxy",)]
    tables = {
        code: json.loads((assets.locales / f"{code}.json").read_text(encoding="utf-8")) for code in ("zh_CN", "en_US")
    }
    help_key = spec.text_key("help")
    placeholder_key = spec.text_key("placeholder")
    for key in (help_key, placeholder_key):
        tables["en_US"].pop(key)
        if not fallback:
            tables["zh_CN"].pop(key)
    with monkeypatch.context() as patch:
        patch.setattr(isolated_lang, "_translations", tables)
        isolated_lang.set_language("en_US")
    form = ConfigForm({FieldGroup.NETWORK: (spec,)}, editor)
    try:
        control = cast("LineEdit", form.adapters[spec.path].control)
        assert control.placeholderText() == (tables["zh_CN"][placeholder_key] if fallback else "")
        hints = form.findChildren(HelpHintButton)
        assert [hint.help_text.key for hint in hints] == ([help_key] if fallback else [])
        if fallback:
            assert hints[0].accessibleDescription() == tables["zh_CN"][help_key]
    finally:
        form.deleteLater()
        app.processEvents()


def test_retranslate_preserves_unknown_purchase_and_updates_preview_error(
    config_editor: tuple[QApplication, ConfigEditorWidget], isolated_lang: Lang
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
    isolated_lang.set_language("en_US" if isolated_lang.get_language() != "en_US" else "zh_CN")

    form.retranslate()

    assert mode.text() == tr("config.value.unknown", value="future")
    assert form.value(path) == draft
    assert form.preview.image.text() == tr("config.validation.selected_area_format")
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
    assert editor._sidebar.users_list.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert editor._sidebar.users_list.textElideMode() == Qt.TextElideMode.ElideRight
    editor.user_detail_card.set_value(("identifier",), "very_long_user_identifier_" * 4)
    editor.user_detail_card.set_value(("min_paint_charges",), "bad")
    QApplication.sendEvent(
        editor.user_detail_card.adapters[("min_paint_charges",)].control,
        QFocusEvent(QEvent.Type.FocusOut),
    )
    app.processEvents()
    painted: list[tuple[int, int]] = []
    paint_count = navigation_module._paint_count

    def record(painter: QPainter, rect: QRect, count: int) -> None:
        painted.append((rect.right(), count))
        paint_count(painter, rect, count)

    monkeypatch.setattr(navigation_module, "_paint_count", record)
    editor._sidebar.users_list.grab()
    assert painted
    assert all(count == 1 and right <= editor._sidebar.users_list.viewport().rect().right() for right, count in painted)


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
        assert "#ffd1d5db" in editor._header.status_label.styleSheet().lower()
        assert editor._header.status_label.font().weight() == QFont.Weight.DemiBold
        assert "#fffde68a" in editor._runtime_banner.label.styleSheet().lower()

        setTheme(Theme.LIGHT)
        app.processEvents()
        assert "#ff57606a" in editor._sidebar.users_section_label.styleSheet().lower()
        assert "#ff4b5563" in editor._header.status_label.styleSheet().lower()
        assert "#ff78350f" in editor._runtime_banner.label.styleSheet().lower()
    finally:
        setTheme(previous_theme)
        app.processEvents()


def test_global_settings_button_paints_focus_and_pressed_states(
    config_editor: tuple[QApplication, ConfigEditorWidget],
) -> None:
    app, editor = config_editor
    button = editor._sidebar.global_button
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
