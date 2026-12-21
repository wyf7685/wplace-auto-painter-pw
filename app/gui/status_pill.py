from typing import override

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPaintEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QWidget
from qfluentwidgets import CaptionLabel

from . import colors
from .theme import ThemeContext, bind_theme, current_theme, set_label_color


class _StatusDot(QWidget):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._color = QColor(colors.PILLS["neutral"].dot.light)
        self.setFixedSize(8, 8)

    def set_color(self, color: str) -> None:
        self._color = QColor(color)
        self.update()

    @override
    def paintEvent(self, _event: QPaintEvent) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._color)
            painter.drawEllipse(self.rect())


class StatusPill(QFrame):
    def __init__(self, parent: QWidget, *, show_dot: bool = False) -> None:
        super().__init__(parent)
        self.setObjectName("statusPill")
        self._tone: colors.SemanticTone = "neutral"
        self._dot = _StatusDot(self) if show_dot else None
        layout = QHBoxLayout(self)
        padding = 4 if show_dot else 3
        layout.setContentsMargins(10, padding, 10, padding)
        layout.setSpacing(6)
        if self._dot is not None:
            layout.addWidget(self._dot, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.label = CaptionLabel(self)
        font = self.label.font()
        font.setWeight(QFont.Weight.DemiBold)
        self.label.setFont(font)
        layout.addWidget(self.label, alignment=Qt.AlignmentFlag.AlignVCenter)
        bind_theme(self)

    def set_tone(self, tone: colors.SemanticTone) -> None:
        if tone != self._tone:
            self._tone = tone
            self._apply_theme(current_theme())

    def _apply_theme(self, theme: ThemeContext) -> None:
        palette = colors.PILLS[self._tone]
        bg = theme.color(palette.bg)
        radius = 11 if self._dot is not None else 10
        self.setStyleSheet(f"QFrame#statusPill {{ background-color: {bg}; border-radius: {radius}px; border: none; }}")
        set_label_color(self.label, palette.fg)
        if self._dot is not None:
            self._dot.set_color(theme.color(palette.dot))
