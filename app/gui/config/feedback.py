from typing import override

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QStyle, QStyleOptionButton, QStyleOptionViewItem, QWidget
from qfluentwidgets import (
    BodyLabel,
    CheckBox,
    ComboBox,
    LineEdit,
    PushButton,
    TextEdit,
    isDarkTheme,
    setCustomStyleSheet,
    setFont,
)
from qfluentwidgets.components.widgets.list_view import ListItemDelegate

from app.i18n import tr

_LIGHT = "#B42318"
_DARK = "#FF99A4"
_LIGHT_BORDER = "#D97770"
_DARK_BORDER = "#C5747D"
_MAX_LAYOUT_WIDTH = 16_777_215


class ErrorLabel(BodyLabel):
    def __init__(self) -> None:
        super().__init__()
        self.setTextColor(QColor(_LIGHT), QColor(_DARK))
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
        color = QColor(
            (_DARK if focused else _DARK_BORDER) if isDarkTheme() else (_LIGHT if focused else _LIGHT_BORDER)
        )
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.checkState() == Qt.CheckState.Unchecked:
                fill = QColor(color)
                fill.setAlpha(28 if isDarkTheme() else 16)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(fill)
                painter.drawRoundedRect(QRectF(rect), 4.5, 4.5)
            painter.setPen(QPen(color, 1.8 if focused else 1.2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            inset = 0.9 if focused else 0.6
            painter.drawRoundedRect(QRectF(rect).adjusted(inset, inset, -inset, -inset), 4.0, 4.0)


class ErrorBanner(QFrame):
    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("configErrorBanner")
        self.setStyleSheet(
            "QFrame#configErrorBanner { background: rgba(232, 90, 100, 0.10);"
            " border: 1px solid rgba(232, 90, 100, 0.32); border-radius: 7px; }"
            "QLabel#configErrorIcon { border: 1px solid rgba(220, 84, 98, 0.85); border-radius: 8px; }"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 5, 6, 5)
        layout.setSpacing(8)
        icon = BodyLabel("!")
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setFixedSize(16, 16)
        icon.setObjectName("configErrorIcon")
        icon.setTextColor(QColor(_LIGHT), QColor(_DARK))
        setFont(icon, 11)
        self.summary = BodyLabel()
        self.summary.setTextColor(QColor(_LIGHT), QColor(_DARK))
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.button = PushButton()
        layout.addWidget(icon)
        layout.addWidget(self.summary, 1)
        layout.addWidget(self.button)
        self.hide()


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

    setCustomStyleSheet(control, style(_LIGHT_BORDER, _LIGHT), style(_DARK_BORDER, _DARK))


def _badge_font(base: QFont) -> QFont:
    font = QFont(base)
    font.setPixelSize(11)
    font.setBold(True)
    return font


def _badge_width(base: QFont, count: int) -> int:
    return max(20, QFontMetrics(_badge_font(base)).horizontalAdvance(str(count)) + 10)


def _paint_count(painter: QPainter, rect: QRect, count: int) -> None:
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    font = _badge_font(painter.font())
    painter.setFont(font)
    text = str(count)
    width = _badge_width(font, count)
    badge = QRect(rect.right() - width - 9, rect.center().y() - 9, width, 18)
    color = QColor(_DARK if isDarkTheme() else _LIGHT)
    fill = QColor(color)
    fill.setAlpha(40 if isDarkTheme() else 24)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(fill)
    painter.drawRoundedRect(badge, 9, 9)
    painter.setPen(color)
    painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, text)
    painter.restore()


class UserErrorDelegate(ListItemDelegate):
    @override
    def initStyleOption(self, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        super().initStyleOption(option, index)
        if count := index.data(Qt.ItemDataRole.UserRole):
            option.rect.adjust(0, 0, -(_badge_width(option.font, count) + 18), 0)

    @override
    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        super().paint(painter, option, index)
        if count := index.data(Qt.ItemDataRole.UserRole):
            _paint_count(painter, option.rect, count)


class GlobalSettingsButton(PushButton):
    def __init__(self) -> None:
        super().__init__()
        self.setText(tr("config.global.title"))
        self._count = 0
        self.setMinimumWidth(self.fontMetrics().horizontalAdvance(self.text()) + 82)

    def set_error_count(self, count: int) -> None:
        if count != self._count:
            self._count = count
            summary = tr("config.errors.count", count=count) if count else ""
            self.setToolTip(summary)
            self.setAccessibleDescription(summary)
            self.update()

    @override
    def paintEvent(self, e: QPaintEvent) -> None:
        super().paintEvent(e)
        if self._count:
            with QPainter(self) as painter:
                _paint_count(painter, self.rect(), self._count)
