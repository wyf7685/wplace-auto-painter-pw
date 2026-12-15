from copy import deepcopy
from typing import ClassVar, LiteralString, cast, override

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFormLayout, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, CheckBox, ComboBox, LineEdit, MessageBoxBase, PushButton, TextEdit

from app.i18n import lang, tr
from app.schemas.fields import FieldKind, FieldPath, RawValue

from .feedback import ErrorCheckBox, ErrorLabel
from .fields import FieldSpec
from .help_hint import HelpFieldLabel
from .preferred_colors import PreferredColorsEditor


def display_text(value: RawValue) -> str:
    return "" if value is None else str(value)


def _populate_combo(combo: ComboBox, spec: FieldSpec, current: str) -> list[str]:
    combo.clear()
    choices: list[str] = list(spec.choices)
    combo.addItems([tr(key) for key in spec.choice_labels])
    if current not in choices:
        choices.append(current)
        combo.addItem(tr("config.value.unknown", value=current))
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
        if isinstance(control, LineEdit | TextEdit) and lang.has_translation(spec.placeholder_key):
            control.setPlaceholderText(tr(spec.placeholder_key))
        layout.addWidget(control, 1)
        if spec.kind in {FieldKind.SOURCE, FieldKind.AREA}:
            key = "config.template_source.browse" if spec.kind == FieldKind.SOURCE else "config.selected_area.edit"
            self.action_button = PushButton(tr(key))
            self.action_button.clicked.connect(self.action_requested)
            layout.addWidget(self.action_button)
        if spec.kind == FieldKind.SOURCE and isinstance(control, LineEdit):
            self.clear_button = PushButton(tr("config.template_source.clear"))
            self.clear_button.setEnabled(False)
            control.textChanged.connect(lambda text: self.clear_button.setEnabled(bool(text)))
            self.clear_button.clicked.connect(control.clear)
            layout.addWidget(self.clear_button)
        self.setFocusProxy(control)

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
                self.control.setText("" if isinstance(value, bool) else tr("config.value.invalid"))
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
        for name, control in (("target_max", self.target), ("retain_droplets", self.retain)):
            placeholder_key = spec.text_key("placeholder", name)
            if lang.has_translation(placeholder_key):
                control.setPlaceholderText(tr(placeholder_key))
        self.target_label = HelpFieldLabel(
            spec.text_key("label", "target_max"), spec.text_key("help", "target_max"), self
        )
        self.retain_label = HelpFieldLabel(
            spec.text_key("label", "retain_droplets"), spec.text_key("help", "retain_droplets"), self
        )
        layout = QFormLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setVerticalSpacing(5)
        layout.addRow(self.mode)
        self.child_errors: dict[LiteralString, ErrorLabel] = {}
        for name, label, control in (
            ("target_max", self.target_label, self.target),
            ("retain_droplets", self.retain_label, self.retain),
        ):
            layout.addRow(label, control)
            self.child_errors[name] = ErrorLabel()
            layout.setWidget(layout.rowCount(), QFormLayout.ItemRole.FieldRole, self.child_errors[name])
        self._choice_values: list[str] = list(spec.choices)
        self.mode.addItems([tr(key) for key in spec.choice_labels])
        self.mode.currentIndexChanged.connect(self._purchase_changed)
        self.target.textChanged.connect(self._purchase_changed)
        self.retain.textChanged.connect(self._purchase_changed)
        self.control = self.mode
        self.mode.setObjectName("configField.auto_purchase")
        self.setFocusProxy(self.mode)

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
        self.action_button = PushButton(tr("config.colors.edit"))
        self.summary = BodyLabel()
        self.summary.setWordWrap(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.summary, 1)
        layout.addWidget(self.action_button)
        self.action_button.clicked.connect(self._edit)
        self.control = self.action_button
        self.setFocusProxy(self.action_button)

    @override
    def set_value(self, value: RawValue) -> None:
        self._raw = deepcopy(value)
        if isinstance(value, list):
            text = ", ".join(display_text(item) for item in value)
            self.summary.setText(text or tr("config.colors.automatic"))
        else:
            self.summary.setText(tr("config.value.invalid"))

    def _edit(self) -> None:
        dialog = MessageBoxBase(self.window())
        dialog.widget.setMinimumWidth(660)
        editor = PreferredColorsEditor()
        original = self.value()
        values = [item for item in original if isinstance(item, str)] if isinstance(original, list) else []
        editor.set_colors(values)
        layout = QVBoxLayout()
        layout.addWidget(BodyLabel(tr(self.spec.label_key)))
        if not isinstance(original, list) or any(item not in self.spec.choices for item in original):
            warning = BodyLabel(tr("config.colors.replace_invalid"))
            warning.setWordWrap(True)
            layout.addWidget(warning)
        layout.addWidget(editor)
        dialog.viewLayout.addLayout(layout)
        dialog.yesButton.setText(tr("area_editor.ok"))
        dialog.cancelButton.setText(tr("area_editor.cancel"))
        if dialog.exec() == int(dialog.DialogCode.Accepted):
            value = cast("RawValue", editor.colors())
            self.set_value(value)
            self.changed.emit(self.value())
        dialog.deleteLater()
