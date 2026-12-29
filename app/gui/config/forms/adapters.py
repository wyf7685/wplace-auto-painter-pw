from copy import deepcopy
from typing import LiteralString, cast, final, override

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFormLayout, QFrame, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    ComboBox,
    FluentIcon,
    LineEdit,
    MessageBoxBase,
    PushButton,
    SubtitleLabel,
    TextEdit,
)

from app.i18n import lang, tr
from app.schemas.fields import FieldKind, FieldPath, RawValue

from ...signals import TypedSignal
from ...theme import ThemeContext, bind_theme, colors
from ...widgets import NoticeBanner, configure_dialog_footer, retranslate_all
from ..fields import FieldSpec
from ..help_hint import HelpFieldLabel
from .feedback import ErrorCheckBox, ErrorLabel
from .preferred_colors import PreferredColorsEditor

LABEL_COLUMN_WIDTH = 168


def display_text(value: RawValue) -> str:
    return "" if value is None else str(value)


def _choice_text(spec: FieldSpec, index: int, value: str) -> str:
    labels = spec.choice_labels
    return tr(labels[index]) if index < len(labels) else tr("config.value.unknown", value=value)


def _populate_combo(combo: ComboBox, spec: FieldSpec, current: str | None = None) -> list[str]:
    combo.clear()
    choices: list[str] = list(spec.choices)
    if current is not None and current not in choices:
        choices.append(current)
    for index, value in enumerate(choices):
        combo.addItem(_choice_text(spec, index, value))
    if current is not None:
        combo.setCurrentIndex(choices.index(current))
    return choices


def _retranslate_combo(combo: ComboBox, spec: FieldSpec, choices: list[str]) -> None:
    for index, value in enumerate(choices):
        combo.setItemText(index, _choice_text(spec, index, value))


def _placeholder(key: LiteralString) -> str:
    return tr(key) if lang.has_translation(key) else ""


class FieldAdapter(QWidget):
    """Keep the exact raw value until the user actually edits the control."""

    changed = TypedSignal[RawValue]()
    action_requested = Signal()
    control: QWidget

    @staticmethod
    def of(spec: FieldSpec, parent: QWidget | None = None) -> FieldAdapter:
        return _ADAPTERS[spec.kind](spec, parent)

    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.spec = spec
        self._raw: RawValue = None
        self._loading = False

    def _install_control(self, control: QWidget) -> QHBoxLayout:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.control = control
        control.setObjectName("configField." + ".".join(self.spec.path))
        layout.addWidget(control, 1)
        self.setFocusProxy(control)
        return layout

    def retranslate(self) -> None:
        raise NotImplementedError

    def value(self) -> RawValue:
        return deepcopy(self._raw)

    def focus_target(self, path: FieldPath) -> QWidget:  # noqa: ARG002
        return self.control

    @final
    def set_value(self, value: RawValue) -> None:
        previous = self._loading
        self._loading = True
        try:
            self._raw = deepcopy(value)
            self._apply_value(self._raw)
        finally:
            self._loading = previous

    def _apply_value(self, value: RawValue, /) -> None:
        raise NotImplementedError

    @final
    def publish(self, value: RawValue) -> None:
        if not self._loading:
            self._raw = deepcopy(value)
            self.changed.emit(self.value())


class LineEditAdapter(FieldAdapter):
    @override
    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self.line_edit = LineEdit()
        self._translate_placeholder()
        self.line_edit.textChanged.connect(self.publish)
        self._row = self._install_control(self.line_edit)

    def _add_action(self, icon: FluentIcon) -> PushButton:
        button = PushButton(icon, "")
        button.clicked.connect(self.action_requested)
        self._row.addWidget(button)
        return button

    def _translate_placeholder(self) -> None:
        self.line_edit.setPlaceholderText(_placeholder(self.spec.placeholder_key))

    @override
    def retranslate(self) -> None:
        self._translate_placeholder()

    @override
    def _apply_value(self, value: RawValue, /) -> None:
        self.line_edit.setText(display_text(value))


class SourceAdapter(LineEditAdapter):
    @override
    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self.line_edit.setReadOnly(True)
        self.original_paths: dict[str, str] = {}
        self.action_button = self._add_action(FluentIcon.FOLDER)
        self.clear_button = PushButton()
        self._translate_buttons()
        self.clear_button.setEnabled(False)
        self.line_edit.textChanged.connect(lambda text: self.clear_button.setEnabled(bool(text)))
        self.clear_button.clicked.connect(self.line_edit.clear)
        self._row.addWidget(self.clear_button)

    @override
    def retranslate(self) -> None:
        super().retranslate()
        self._translate_buttons()

    @override
    def _apply_value(self, value: RawValue, /) -> None:
        source = display_text(value)
        self.line_edit.setText(self.original_paths.get(source, source))

    def _translate_buttons(self) -> None:
        self.action_button.setText(tr("config.template_source.browse"))
        self.clear_button.setText(tr("config.template_source.clear"))


class AreaAdapter(LineEditAdapter):
    @override
    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self.action_button = self._add_action(FluentIcon.EDIT)
        self._translate_button()

    @override
    def retranslate(self) -> None:
        super().retranslate()
        self._translate_button()

    def _translate_button(self) -> None:
        self.action_button.setText(tr("config.selected_area.edit"))


class MultilineAdapter(FieldAdapter):
    @override
    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self.text_edit = TextEdit()
        self.text_edit.setFixedHeight(72)
        self.text_edit.textChanged.connect(self._text_changed)
        self._install_control(self.text_edit)
        self.retranslate()

    @override
    def retranslate(self) -> None:
        self.text_edit.setPlaceholderText(_placeholder(self.spec.placeholder_key))

    @override
    def _apply_value(self, value: RawValue, /) -> None:
        self.text_edit.setPlainText(display_text(value))

    def _text_changed(self) -> None:
        if not self._loading:
            self.publish(self.text_edit.toPlainText())


class BoolAdapter(FieldAdapter):
    @override
    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self.checkbox = ErrorCheckBox()
        self.checkbox.toggled.connect(self._boolean_changed)
        self._install_control(self.checkbox)
        self._bound = False

    @override
    def retranslate(self) -> None:
        invalid = self._bound and not isinstance(self._raw, bool)
        self.checkbox.setText(tr("config.value.invalid") if invalid else "")

    @override
    def _apply_value(self, value: RawValue, /) -> None:
        self._bound = True
        self.checkbox.setChecked(value is True)
        self.retranslate()

    def _boolean_changed(self, value: bool) -> None:
        if not self._loading:
            self.checkbox.setText("")
            self.publish(value)


class EnumAdapter(FieldAdapter):
    @override
    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._choice_values: list[str] = []
        self.combo = ComboBox()
        self.combo.currentIndexChanged.connect(self._choice_changed)
        self._install_control(self.combo)

    @override
    def retranslate(self) -> None:
        _retranslate_combo(self.combo, self.spec, self._choice_values)

    @override
    def _apply_value(self, value: RawValue, /) -> None:
        self._choice_values = _populate_combo(self.combo, self.spec, display_text(value))

    def _choice_changed(self, index: int) -> None:
        if 0 <= index < len(self._choice_values):
            self.publish(self._choice_values[index])


class PurchaseAdapter(FieldAdapter):
    """A single field owns purchase mode and its retained branch inputs."""

    @override
    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self.mode = ComboBox()
        self.target = LineEdit()
        self.retain = LineEdit()
        self._translate_placeholders()
        self.mode_label = HelpFieldLabel(spec.label_key, spec.help_key, self, min_width=LABEL_COLUMN_WIDTH)
        self.target_label = HelpFieldLabel(
            spec.text_key("label", "target_max"),
            spec.text_key("help", "target_max"),
            self,
            min_width=LABEL_COLUMN_WIDTH,
        )
        self.retain_label = HelpFieldLabel(
            spec.text_key("label", "retain_droplets"),
            spec.text_key("help", "retain_droplets"),
            self,
            min_width=LABEL_COLUMN_WIDTH,
        )
        layout = QFormLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setHorizontalSpacing(12)
        layout.setVerticalSpacing(6)
        layout.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        layout.addRow(self.mode_label, self.mode)
        self.root_error = ErrorLabel()
        layout.setWidget(layout.rowCount(), QFormLayout.ItemRole.FieldRole, self.root_error)
        self.child_errors: dict[LiteralString, ErrorLabel] = {}
        for name, label, control in (
            ("target_max", self.target_label, self.target),
            ("retain_droplets", self.retain_label, self.retain),
        ):
            layout.addRow(label, control)
            self.child_errors[name] = ErrorLabel()
            layout.setWidget(layout.rowCount(), QFormLayout.ItemRole.FieldRole, self.child_errors[name])
        self._choice_values = _populate_combo(self.mode, spec)
        self.mode.currentIndexChanged.connect(self._purchase_changed)
        self.target.textChanged.connect(self._purchase_changed)
        self.retain.textChanged.connect(self._purchase_changed)
        self.control = self.mode
        self.mode.setObjectName("configField.auto_purchase")
        self.setFocusProxy(self.mode)

    def _translate_placeholders(self) -> None:
        for name, control in (("target_max", self.target), ("retain_droplets", self.retain)):
            control.setPlaceholderText(_placeholder(self.spec.text_key("placeholder", name)))

    @override
    def retranslate(self) -> None:
        _retranslate_combo(self.mode, self.spec, self._choice_values)
        retranslate_all(
            self.mode_label,
            self.target_label,
            self.retain_label,
        )
        self._translate_placeholders()

    @override
    def focus_target(self, path: FieldPath) -> QWidget:
        if path == ("target_max",) and not self.target.isHidden():
            return self.target
        if path == ("retain_droplets",) and not self.retain.isHidden():
            return self.retain
        return self.mode

    @override
    def _apply_value(self, value: RawValue, /) -> None:
        data = value if isinstance(value, dict) else {}
        choice = display_text(data.get("type", "none"))
        self._choice_values = _populate_combo(self.mode, self.spec, choice)
        self.target.setText(display_text(data.get("target_max", "")))
        self.retain.setText(display_text(data.get("retain_droplets", "0")))
        self._sync_visibility(choice)

    def _sync_visibility(self, choice: str) -> None:
        for widget in (self.target_label, self.target):
            widget.setVisible(choice == "max_charges")
        for widget in (self.retain_label, self.retain):
            widget.setVisible(choice in {"max_charges", "charges"})

    def _purchase_changed(self) -> None:
        index: int = self.mode.currentIndex()
        if self._loading or not 0 <= index < len(self._choice_values):
            return
        choice = self._choice_values[index]
        self._sync_visibility(choice)
        self.publish({"type": choice, "target_max": self.target.text(), "retain_droplets": self.retain.text()})


class ColorsAdapter(FieldAdapter):
    @override
    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent)
        self._raw = []
        self._summary_box = QFrame(self)
        self._summary_box.setObjectName("colorsSummaryBox")
        box_layout = QHBoxLayout(self._summary_box)
        box_layout.setContentsMargins(11, 5, 11, 5)
        self.summary = BodyLabel(self._summary_box)
        self.summary.setWordWrap(True)
        box_layout.addWidget(self.summary, 1)

        self.action_button = PushButton(FluentIcon.PALETTE, "")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(self._summary_box, 1)
        layout.addWidget(self.action_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.action_button.clicked.connect(self._edit)
        self.control = self.action_button
        self.setFocusProxy(self.action_button)

        bind_theme(self)
        self.retranslate()

    def _apply_theme(self, theme: ThemeContext) -> None:
        bg = theme.color(colors.SURFACE_SUBTLE)
        border = theme.color(colors.BORDER_SUBTLE)
        self._summary_box.setStyleSheet(
            f"QFrame#colorsSummaryBox {{ background: {bg}; border: 1px solid {border}; border-radius: 6px; }}"
        )

    @override
    def _apply_value(self, _value: RawValue, /) -> None:
        self._refresh_summary()

    @override
    def retranslate(self) -> None:
        self.action_button.setText(tr("config.colors.edit"))
        self._refresh_summary()

    def _refresh_summary(self) -> None:
        if isinstance(self._raw, list):
            text = ", ".join(display_text(item) for item in self._raw)
            self.summary.setText(text or tr("config.colors.automatic"))
        else:
            self.summary.setText(tr("config.value.invalid"))

    def _edit(self) -> None:
        dialog = MessageBoxBase(self.window())
        dialog.widget.setMinimumWidth(740)
        editor = PreferredColorsEditor()
        original = self.value()
        values = [item for item in original if isinstance(item, str)] if isinstance(original, list) else []
        editor.set_colors(values)

        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(SubtitleLabel(tr(self.spec.label_key), dialog.widget))
        if not isinstance(original, list) or any(item not in self.spec.choices for item in original):
            banner = NoticeBanner("warning", dialog.widget)
            banner.label.setText(tr("config.colors.replace_invalid"))
            layout.addWidget(banner)
        layout.addWidget(editor)
        dialog.viewLayout.addLayout(layout)
        dialog.yesButton.setText(tr("common.ok"))
        dialog.cancelButton.setText(tr("common.cancel"))
        configure_dialog_footer(dialog)
        if dialog.exec() == int(dialog.DialogCode.Accepted):
            value = cast("RawValue", editor.colors())
            self.set_value(value)
            self.changed.emit(self.value())
        dialog.deleteLater()


_ADAPTERS: dict[FieldKind, type[FieldAdapter]] = {
    FieldKind.TEXT: LineEditAdapter,
    FieldKind.INT: LineEditAdapter,
    FieldKind.OPTIONAL_INT: LineEditAdapter,
    FieldKind.COORDS: LineEditAdapter,
    FieldKind.SOURCE: SourceAdapter,
    FieldKind.AREA: AreaAdapter,
    FieldKind.MULTILINE: MultilineAdapter,
    FieldKind.BOOL: BoolAdapter,
    FieldKind.ENUM: EnumAdapter,
    FieldKind.PURCHASE: PurchaseAdapter,
    FieldKind.COLORS: ColorsAdapter,
}
