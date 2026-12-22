from typing import override

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QStyle, QStyleOptionButton, QWidget
from qfluentwidgets import BodyLabel, CheckBox, ComboBox, LineEdit, PushButton, TextEdit, setCustomStyleSheet, setFont

from ...theme import colors, current_theme, set_label_color

_MAX_LAYOUT_WIDTH = 16_777_215


class ErrorLabel(BodyLabel):
    def __init__(self) -> None:
        super().__init__()
        set_label_color(self, colors.ERROR_ACCENT)
        setFont(self, 12)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.setWordWrap(True)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.hide()

    @override
    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        if not self.text():
            return hint
        # QFormLayout treats sizeHint().height() as a floor for FieldRole rows;
        # avoid QLabel's narrow-width wrapped height guess.
        height = self.heightForWidth(_MAX_LAYOUT_WIDTH)
        return QSize(hint.width(), height) if height > 0 else hint


class ErrorCheckBox(CheckBox):
    def __init__(self) -> None:
        super().__init__()
        self._error = False

    def is_error(self) -> bool:
        return self._error

    def set_error(self, invalid: bool) -> None:
        if invalid != self._error:
            self._error = invalid
            self.update()

    @override
    def paintEvent(self, e: QPaintEvent) -> None:
        super().paintEvent(e)
        if not self._error:
            return
        opt = QStyleOptionButton()
        opt.initFrom(self)
        rect = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, opt, self)
        focused = self.hasFocus()
        theme = current_theme()
        color = QColor(theme.color(colors.ERROR_ACCENT if focused else colors.ERROR_BORDER))
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.checkState() == Qt.CheckState.Unchecked:
                fill = QColor(color)
                fill.setAlpha(theme.choose(16, 28))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(fill)
                painter.drawRoundedRect(QRectF(rect), 4.5, 4.5)
            painter.setPen(QPen(color, 1.8 if focused else 1.2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            inset = 0.9 if focused else 0.6
            painter.drawRoundedRect(QRectF(rect).adjusted(inset, inset, -inset, -inset), 4.0, 4.0)


def set_control_error(control: QWidget, invalid: bool) -> None:
    if isinstance(control, ErrorCheckBox):
        control.set_error(invalid)
        return
    if isinstance(control, LineEdit):
        control.setError(invalid)
    elif isinstance(control, TextEdit):
        # Fluent draws its own accent underline above the text edit's stylesheet.
        control.layer.setVisible(not invalid)
    elif not isinstance(control, ComboBox | PushButton):
        return
    name = type(control).__name__

    def style(border: str, focus: str) -> str:
        if not invalid:
            return ""
        return (
            f"{name}, {name}:hover, {name}:focus {{ border: 1px solid {border}; }}"
            f"{name}:focus {{ border-bottom: 2px solid {focus}; }}"
        )

    setCustomStyleSheet(
        control,
        style(colors.ERROR_BORDER.light, colors.ERROR_ACCENT.light),
        style(colors.ERROR_BORDER.dark, colors.ERROR_ACCENT.dark),
    )
