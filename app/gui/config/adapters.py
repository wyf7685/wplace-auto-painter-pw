import contextlib
from copy import deepcopy
from typing import ClassVar, LiteralString, cast, override

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFormLayout, QFrame, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CheckBox,
    ComboBox,
    FluentIcon,
    IconWidget,
    InfoBarIcon,
    LineEdit,
    MessageBoxBase,
    PushButton,
    SubtitleLabel,
    TextEdit,
    isDarkTheme,
    qconfig,
)

from app.i18n import lang, tr
from app.schemas.fields import FieldKind, FieldPath, RawValue

from ..dialogs import configure_dialog_footer
from ..retranslation import retranslate_all
from .feedback import ErrorCheckBox, ErrorLabel
from .fields import FieldSpec
from .help_hint import HelpFieldLabel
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


class FieldAdapter(QWidget):
    """Keep the exact raw value until the user actually edits the control."""

    _adapter_registry: ClassVar[dict[FieldKind, type[FieldAdapter]]] = {}
    kind: ClassVar[FieldKind | None] = None

    @override
    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        if cls.kind is not None:
            cls._adapter_registry[cls.kind] = cls

    @classmethod
    def of(cls, spec: FieldSpec, parent: QWidget | None = None) -> FieldAdapter:
        return cls._adapter_registry.get(spec.kind, FieldAdapter)(spec, parent)

    changed = Signal(object)
    action_requested = Signal()

    def _init_base(self, spec: FieldSpec, parent: QWidget | None, *, default_raw: RawValue = None) -> None:
        QWidget.__init__(self, parent)
        self.spec = spec
        self._raw: RawValue = default_raw
        self._loading = False
        self._choice_values: list[str] = []
        self.action_button: PushButton | None = None

    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        self._init_base(spec, parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.control: QWidget
        if spec.kind == FieldKind.BOOL:
            control = ErrorCheckBox()
            control.toggled.connect(self._boolean_changed)
        elif spec.kind == FieldKind.ENUM:
            control = ComboBox()
            control.currentIndexChanged.connect(self._choice_changed)
        elif spec.kind == FieldKind.MULTILINE:
            control = TextEdit()
            control.setFixedHeight(72)
            control.textChanged.connect(self._text_changed)
        else:
            control = LineEdit()
            if spec.kind == FieldKind.SOURCE:
                control.setReadOnly(True)
            control.textChanged.connect(self._text_changed)
        self.control = control
        self.control.setObjectName("configField." + ".".join(spec.path))
        layout.addWidget(control, 1)
        if spec.kind in {FieldKind.SOURCE, FieldKind.AREA}:
            is_source = spec.kind == FieldKind.SOURCE
            icon = FluentIcon.FOLDER if is_source else FluentIcon.EDIT
            self.action_button = PushButton(icon, "")
            self.action_button.clicked.connect(self.action_requested)
            layout.addWidget(self.action_button)
        if spec.kind == FieldKind.SOURCE and isinstance(control, LineEdit):
            self.clear_button = PushButton()
            self.clear_button.setEnabled(False)
            control.textChanged.connect(lambda text: self.clear_button.setEnabled(bool(text)))
            self.clear_button.clicked.connect(control.clear)
            layout.addWidget(self.clear_button)
        self.setFocusProxy(control)
        self.retranslate()

    def retranslate(self) -> None:
        control = self.control
        if isinstance(control, LineEdit | TextEdit):
            key = self.spec.placeholder_key
            control.setPlaceholderText(tr(key) if lang.has_translation(key) else "")
        elif isinstance(control, ComboBox):
            for index, value in enumerate(self._choice_values):
                control.setItemText(index, _choice_text(self.spec, index, value))
        elif isinstance(control, CheckBox):
            self._refresh_boolean_warning(control)
        if self.action_button is not None:
            if self.spec.kind == FieldKind.SOURCE:
                self.action_button.setText(tr("config.template_source.browse"))
                self.clear_button.setText(tr("config.template_source.clear"))
            else:
                self.action_button.setText(tr("config.selected_area.edit"))

    def value(self) -> RawValue:
        return deepcopy(self._raw)

    def focus_target(self, path: FieldPath) -> QWidget:  # noqa: ARG002
        return self.control

    def set_value(self, value: RawValue) -> None:
        self._loading = True
        try:
            self._raw = deepcopy(value)
            if isinstance(self.control, CheckBox):
                self.control.setChecked(value is True)
                self._refresh_boolean_warning(self.control)
            elif isinstance(self.control, ComboBox):
                self._choice_values = _populate_combo(self.control, self.spec, display_text(value))
            elif isinstance(self.control, TextEdit):
                self.control.setPlainText(display_text(value))
            elif isinstance(self.control, LineEdit):
                self.control.setText(display_text(value))
        finally:
            self._loading = False

    def publish(self, value: RawValue) -> None:
        if not self._loading:
            self._raw = deepcopy(value)
            self.changed.emit(self.value())

    def _refresh_boolean_warning(self, control: CheckBox) -> None:
        control.setText("" if isinstance(self._raw, bool) else tr("config.value.invalid"))

    def _boolean_changed(self, value: bool) -> None:
        if not self._loading and isinstance(self.control, CheckBox):
            self.control.setText("")
        self.publish(value)

    def _choice_changed(self, index: int) -> None:
        if 0 <= index < len(self._choice_values):
            self.publish(self._choice_values[index])

    def _text_changed(self) -> None:
        if isinstance(self.control, TextEdit):
            self.publish(self.control.toPlainText())
        elif isinstance(self.control, LineEdit):
            self.publish(self.control.text())


class PurchaseAdapter(FieldAdapter):
    """A single field owns purchase mode and its retained branch inputs."""

    kind = FieldKind.PURCHASE

    @override
    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        self._init_base(spec, parent)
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
            key = self.spec.text_key("placeholder", name)
            control.setPlaceholderText(tr(key) if lang.has_translation(key) else "")

    @override
    def retranslate(self) -> None:
        super().retranslate()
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
    def set_value(self, value: RawValue) -> None:
        self._loading = True
        try:
            self._raw = deepcopy(value)
            data = value if isinstance(value, dict) else {}
            choice = display_text(data.get("type", "none"))
            self._choice_values = _populate_combo(self.mode, self.spec, choice)
            self.target.setText(display_text(data.get("target_max", "")))
            self.retain.setText(display_text(data.get("retain_droplets", "0")))
            self._sync_visibility(choice)
        finally:
            self._loading = False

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
    kind = FieldKind.COLORS

    @override
    def __init__(self, spec: FieldSpec, parent: QWidget | None = None) -> None:
        self._init_base(spec, parent, default_raw=[])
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

        qconfig.themeChanged.connect(self._apply_summary_style)
        self.destroyed.connect(self._disconnect_theme)
        self._apply_summary_style()
        self.retranslate()

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._apply_summary_style)

    def _apply_summary_style(self, *_args: object) -> None:
        dark = isDarkTheme()
        bg = "rgba(255, 255, 255, 0.045)" if dark else "rgba(0, 0, 0, 0.024)"
        border = "rgba(255, 255, 255, 0.09)" if dark else "rgba(0, 0, 0, 0.08)"
        self._summary_box.setStyleSheet(
            f"QFrame#colorsSummaryBox {{ background: {bg}; border: 1px solid {border}; border-radius: 6px; }}"
        )

    @override
    def set_value(self, value: RawValue) -> None:
        self._raw = deepcopy(value)
        self._refresh_summary()

    @override
    def retranslate(self) -> None:
        cast("PushButton", self.action_button).setText(tr("config.colors.edit"))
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
            banner = QFrame(dialog.widget)
            banner.setObjectName("colorsReplaceBanner")
            dark = isDarkTheme()
            bg = "rgba(245, 158, 11, 0.12)" if dark else "rgba(245, 158, 11, 0.08)"
            border = "rgba(251, 191, 36, 0.28)" if dark else "rgba(217, 119, 6, 0.25)"
            banner.setStyleSheet(
                f"QFrame#colorsReplaceBanner {{ background: {bg}; border: 1px solid {border}; border-radius: 6px; }}"
            )
            banner_layout = QHBoxLayout(banner)
            banner_layout.setContentsMargins(12, 8, 12, 8)
            banner_layout.setSpacing(10)
            icon = IconWidget(InfoBarIcon.WARNING, banner)
            icon.setFixedSize(16, 16)
            warning = BodyLabel(tr("config.colors.replace_invalid"), banner)
            warning.setWordWrap(True)
            banner_layout.addWidget(icon, alignment=Qt.AlignmentFlag.AlignVCenter)
            banner_layout.addWidget(warning, 1)
            layout.addWidget(banner)
        layout.addWidget(editor)
        dialog.viewLayout.addLayout(layout)
        dialog.yesButton.setText(tr("area_editor.ok"))
        dialog.cancelButton.setText(tr("area_editor.cancel"))
        configure_dialog_footer(dialog)
        if dialog.exec() == int(dialog.DialogCode.Accepted):
            value = cast("RawValue", editor.colors())
            self.set_value(value)
            self.changed.emit(self.value())
        dialog.deleteLater()
