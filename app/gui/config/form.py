import contextlib
from collections.abc import Mapping
from typing import override

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QFormLayout, QFrame, QVBoxLayout, QWidget
from qfluentwidgets import SimpleCardWidget, SmoothScrollArea, StrongBodyLabel, isDarkTheme, qconfig

from app.i18n import tr
from app.schemas.fields import FieldKind, FieldPath, RawValue

from .adapters import LABEL_COLUMN_WIDTH, FieldAdapter, PurchaseAdapter
from .feedback import ErrorLabel, set_control_error
from .fields import FieldGroup, FieldSpec
from .help_hint import HelpFieldLabel
from .validation import ValidationIssue


class ConfigForm(QWidget):
    """Render declared fields without owning a configuration or user selection."""

    field_changed = Signal(object, object)
    field_blurred = Signal(object)
    action_requested = Signal(object)

    def __init__(self, groups: Mapping[FieldGroup, tuple[FieldSpec, ...]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.adapters: dict[FieldPath, FieldAdapter] = {}
        self._group_layouts: dict[FieldGroup, QFormLayout] = {}
        self._group_titles: dict[FieldGroup, StrongBodyLabel] = {}
        self._field_labels: list[HelpFieldLabel] = []
        self._errors: dict[FieldPath, ErrorLabel] = {}
        self._invalid: set[FieldPath] = set()
        self._loading = False
        self._control_paths: dict[QWidget, FieldPath] = {}
        self._dividers: list[QFrame] = []
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.scroll_area = SmoothScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.scroll_area.viewport().setStyleSheet("background: transparent;")
        host = QWidget()
        host.setObjectName("configFormHost")
        host.setStyleSheet("QWidget#configFormHost { background: transparent; }")
        groups_layout = QVBoxLayout(host)
        groups_layout.setContentsMargins(2, 0, 10, 4)
        groups_layout.setSpacing(12)
        for group, specs in groups.items():
            card = SimpleCardWidget(host)
            layout = QVBoxLayout(card)
            layout.setContentsMargins(18, 14, 18, 16)
            layout.setSpacing(10)
            title = StrongBodyLabel(card)
            self._group_titles[group] = title
            layout.addWidget(title)
            divider = QFrame(card)
            divider.setObjectName("configGroupDivider")
            divider.setFixedHeight(1)
            self._dividers.append(divider)
            layout.addWidget(divider)

            fields_layout = QFormLayout()
            self._group_layouts[group] = fields_layout
            fields_layout.setContentsMargins(0, 2, 0, 0)
            fields_layout.setHorizontalSpacing(12)
            fields_layout.setVerticalSpacing(7)
            fields_layout.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            fields_layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            layout.addLayout(fields_layout)
            groups_layout.addWidget(card)
            for spec in specs:
                adapter = FieldAdapter.of(spec, host)
                if isinstance(adapter, PurchaseAdapter):
                    fields_layout.addRow(adapter)
                    error = adapter.root_error
                else:
                    top_margin = 6 if spec.kind == FieldKind.MULTILINE else 0
                    label = HelpFieldLabel(
                        spec.label_key,
                        spec.help_key,
                        host,
                        min_width=LABEL_COLUMN_WIDTH,
                        top_margin=top_margin,
                    )
                    error = ErrorLabel()
                    self._field_labels.append(label)
                    fields_layout.addRow(label, adapter)
                    fields_layout.setWidget(fields_layout.rowCount(), QFormLayout.ItemRole.FieldRole, error)
                self.adapters[spec.path] = adapter
                self._errors[spec.path] = error
                adapter.changed.connect(lambda value, path=spec.path: self._changed(path, value))
                adapter.action_requested.connect(lambda path=spec.path: self.action_requested.emit(path))
                self._control_paths[adapter.control] = spec.path
                if isinstance(adapter, PurchaseAdapter):
                    for child, child_error in adapter.child_errors.items():
                        self._errors[(*spec.path, child)] = child_error
                    self._control_paths[adapter.target] = (*spec.path, "target_max")
                    self._control_paths[adapter.retain] = (*spec.path, "retain_droplets")
        self._translate_group_titles()
        for control in self._control_paths:
            control.installEventFilter(self)
        groups_layout.addStretch()
        self.scroll_area.setWidget(host)
        root.addWidget(self.scroll_area)

        qconfig.themeChanged.connect(self._apply_divider_style)
        self.destroyed.connect(self._disconnect_theme)
        self._apply_divider_style()

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._apply_divider_style)

    def _apply_divider_style(self, *_args: object) -> None:
        line = "rgba(255, 255, 255, 0.07)" if isDarkTheme() else "rgba(0, 0, 0, 0.06)"
        for divider in self._dividers:
            divider.setStyleSheet(f"QFrame#configGroupDivider {{ background-color: {line}; border: none; }}")

    def _translate_group_titles(self) -> None:
        for group, title in self._group_titles.items():
            title.setText(tr(f"config.group.{group.value}"))

    def retranslate(self) -> None:
        self._translate_group_titles()
        for label in self._field_labels:
            label.retranslate()
        for adapter in self.adapters.values():
            adapter.retranslate()

    def bind(self, values: Mapping[FieldPath, RawValue]) -> None:
        self._loading = True
        try:
            for path, adapter in self.adapters.items():
                adapter.set_value(values[path])
            self.show_issues(())
        finally:
            self._loading = False

    def value(self, path: FieldPath) -> RawValue:
        return self.adapters[path].value()

    def set_value(self, path: FieldPath, value: RawValue) -> None:
        adapter = self.adapters[path]
        if adapter.value() != value:
            adapter.set_value(value)
            self._changed(path, value)

    def _changed(self, path: FieldPath, value: RawValue) -> None:
        if self._loading:
            return
        self.field_changed.emit(path, value)

    def _adapter_path(self, path: FieldPath) -> FieldPath | None:
        return next((registered for registered in self.adapters if path[: len(registered)] == registered), None)

    def show_issues(self, issues: tuple[ValidationIssue, ...]) -> None:
        messages: dict[FieldPath, list[str]] = {}
        for issue in issues:
            path = issue.path if issue.path in self._errors else self._adapter_path(issue.path)
            if path is not None:
                messages.setdefault(path, []).append(issue.message)
        for control, path in self._control_paths.items():
            if (path in messages) != (path in self._invalid):
                set_control_error(control, path in messages)
        for path in self._invalid - messages.keys():
            self._errors[path].hide()
        self._invalid = set(messages)
        for path, details in messages.items():
            error = self._errors[path]
            error.setText("\n".join(details))
            error.setVisible(True)

    def focus_field(self, path: FieldPath) -> None:
        adapter_path = self._adapter_path(path)
        if adapter_path is None:
            self.scroll_area.verticalScrollBar().setValue(0)
            return
        adapter = self.adapters[adapter_path]
        control = adapter.focus_target(path[len(adapter_path) :])

        def focus() -> None:
            self.scroll_area.ensureWidgetVisible(adapter)
            error = self._errors.get(path, self._errors[adapter_path])
            if error.isVisible():
                self.scroll_area.ensureWidgetVisible(error)
            control.setFocus()

        QTimer.singleShot(0, focus)

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type() == QEvent.Type.FocusOut
            and not self._loading
            and isinstance(watched, QWidget)
            and watched in self._control_paths
        ):
            self.field_blurred.emit(self._control_paths[watched])
        return super().eventFilter(watched, event)
