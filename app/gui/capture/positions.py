from typing import override

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeyEvent, QResizeEvent
from PySide6.QtWidgets import QApplication, QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import CaptionLabel, PlainTextEdit, PrimaryPushButton, PushButton

from app.i18n import tr
from app.schemas.coords import WplacePixelCoords

from ..theme import colors, set_label_color
from .region import Locations


class _Lines(PlainTextEdit):
    submitted = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_placeholder = ""

    def set_full_placeholder(self, text: str) -> None:
        self._full_placeholder = text
        self._apply_placeholder()

    def _apply_placeholder(self) -> None:
        width = self.viewport().width() - 8
        if width <= 0 or not self._full_placeholder:
            self.setPlaceholderText(self._full_placeholder)
        else:
            elided = self.fontMetrics().elidedText(self._full_placeholder, Qt.TextElideMode.ElideRight, width)
            self.setPlaceholderText(elided)

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._apply_placeholder()

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        submit_key = event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        if submit_key and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.submitted.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class PositionInput(QWidget):
    """Editing previews the request. Only explicit submission changes the canvas."""

    requested = Signal()
    clipboard_empty = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.locations: Locations | None = None
        self._file = False
        self._ready = True
        self._invalid_line = 0
        self.edit = _Lines(self)
        self.edit.setLineWrapMode(PlainTextEdit.LineWrapMode.NoWrap)
        self.edit.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.append = PushButton(self)
        self.clear = PushButton(self)
        self.apply = PrimaryPushButton(self)
        self.summary = CaptionLabel(self)
        self.summary.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        row = QHBoxLayout()
        row.addWidget(self.edit, 1)
        for button in (self.append, self.clear, self.apply):
            row.addWidget(button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(row)
        layout.addWidget(self.summary)
        self.append.clicked.connect(self._append)
        self.clear.clicked.connect(self.edit.clear)
        self.apply.clicked.connect(self.requested.emit)
        self.edit.submitted.connect(self.apply.click)
        self.edit.textChanged.connect(self._parse)
        self._parse()
        self.retranslate()

    def retranslate(self) -> None:
        placeholder = tr("capture.positions")
        self.edit.set_full_placeholder(placeholder)
        self.edit.setAccessibleName(placeholder)
        self.append.setText(tr("capture.append"))
        self.clear.setText(tr("config.template_source.clear"))
        self.apply.setToolTip("Ctrl+Enter")
        self._feedback()

    def set_source(self, *, file: bool, ready: bool) -> None:
        self._file = file
        self._ready = ready
        self._feedback()

    def _append(self) -> None:
        text = QApplication.clipboard().text().strip()
        if text:
            self.edit.appendPlainText(text)
            self.edit.setFocus()
        else:
            self.clipboard_empty.emit()

    def _parse(self) -> None:
        lines = self.edit.toPlainText().split("\n")
        line_height = self.edit.fontMetrics().height()
        self.edit.setFixedHeight(max(36, line_height * min(len(lines), 5) + 18))
        self.updateGeometry()
        points: list[WplacePixelCoords] = []
        self._invalid_line = 0
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                points.append(WplacePixelCoords.parse(line))
            except ValueError:
                self._invalid_line = number
                break
        self.locations = None
        if points and not self._invalid_line:
            self.locations = Locations(len(points), *WplacePixelCoords.bounding_box(points))
        self._feedback()

    def _feedback(self) -> None:
        loc = self.locations
        if loc and not loc.single:
            self.apply.setText(tr("capture.select") if self._file else tr("capture.load_area"))
        else:
            self.apply.setText(tr("capture.locate") if self._file else tr("capture.load_nearby"))
        self.apply.setEnabled(loc is not None and self._ready)
        self.clear.setEnabled(not self.edit.document().isEmpty())
        set_label_color(self.summary, colors.ERROR_ACCENT if self._invalid_line else colors.TEXT_MUTED)
        if self._invalid_line:
            text = tr("capture.invalid_line", line=self._invalid_line)
        elif not loc:
            text = tr("capture.input_hint")
        elif loc.single:
            text = tr("capture.point", point=loc.start.human_repr())
        else:
            width, height = loc.start.size_with(loc.end)
            text = tr("capture.points", count=loc.count, point=loc.start.human_repr(), width=width, height=height)
        self.summary.setText(text)
        self.updateGeometry()
