import contextlib
from typing import override

from PySide6.QtCore import QEvent, QModelIndex, QPersistentModelIndex, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QEnterEvent, QFont, QFontMetrics, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QStyle,
    QStyleOptionButton,
    QStyleOptionViewItem,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CheckBox,
    ComboBox,
    FluentIcon,
    IconWidget,
    InfoBarIcon,
    LineEdit,
    PushButton,
    TextEdit,
    isDarkTheme,
    qconfig,
    setCustomStyleSheet,
    setFont,
    themeColor,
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
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 7, 8, 7)
        layout.setSpacing(10)
        icon = IconWidget(InfoBarIcon.ERROR, self)
        icon.setFixedSize(16, 16)
        self.summary = BodyLabel()
        self.summary.setTextColor(QColor(_LIGHT), QColor(_DARK))
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.button = PushButton()
        layout.addWidget(icon, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.summary, 1)
        layout.addWidget(self.button, alignment=Qt.AlignmentFlag.AlignVCenter)
        qconfig.themeChanged.connect(self._apply_theme)
        self.destroyed.connect(self._disconnect_theme)
        self._apply_theme()
        self.hide()

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._apply_theme)

    def _apply_theme(self, *_args: object) -> None:
        dark = isDarkTheme()
        bg = "rgba(232, 90, 100, 0.14)" if dark else "rgba(217, 45, 32, 0.065)"
        border = "rgba(255, 153, 164, 0.34)" if dark else "rgba(217, 119, 112, 0.45)"
        self.setStyleSheet(
            f"QFrame#configErrorBanner {{ background: {bg}; border: 1px solid {border}; border-radius: 8px; }}"
        )


class RuntimeLockBanner(QFrame):
    """Subtle notice bar shown while active painting locks account mutations."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("configRuntimeBanner")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(10)
        icon = IconWidget(InfoBarIcon.WARNING, self)
        icon.setFixedSize(16, 16)
        self.label = BodyLabel(self)
        self.retranslate()
        self.label.setTextColor(QColor("#78350f"), QColor("#fde68a"))
        self.label.setWordWrap(True)
        layout.addWidget(icon, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.label, 1)
        qconfig.themeChanged.connect(self._apply_theme)
        self.destroyed.connect(self._disconnect_theme)
        self._apply_theme()
        self.hide()

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._apply_theme)

    def _apply_theme(self, *_args: object) -> None:
        dark = isDarkTheme()
        bg = "rgba(245, 158, 11, 0.12)" if dark else "rgba(245, 158, 11, 0.08)"
        border = "rgba(251, 191, 36, 0.28)" if dark else "rgba(217, 119, 6, 0.26)"
        self.setStyleSheet(
            f"QFrame#configRuntimeBanner {{ background: {bg}; border: 1px solid {border}; border-radius: 8px; }}"
        )

    def retranslate(self) -> None:
        self.label.setText(tr("config.runtime.account_locked"))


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


class GlobalSettingsButton(QAbstractButton):
    """Sidebar navigation item matching Fluent ListWidget selection indicator and error badge."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("globalSettingsNavButton")
        self._count = 0
        self._selected = False
        self._hovered = False
        self.setFixedHeight(36)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        setFont(self, 14)
        self.retranslate()
        qconfig.themeChanged.connect(self._on_theme_changed)
        self.destroyed.connect(self._disconnect_theme)

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._on_theme_changed)

    def _on_theme_changed(self, *_args: object) -> None:
        self.update()

    def retranslate(self) -> None:
        self.setText(tr("config.global.title"))
        self.setMinimumWidth(self.fontMetrics().horizontalAdvance(self.text()) + 76)
        self._refresh_summary()

    def _refresh_summary(self) -> None:
        summary = tr("config.errors.count", count=self._count) if self._count else ""
        self.setToolTip(summary)
        self.setAccessibleDescription(summary)

    def is_selected(self) -> bool:
        return self._selected

    def set_selected(self, selected: bool) -> None:
        if selected != self._selected:
            self._selected = selected
            self.update()

    def set_error_count(self, count: int) -> None:
        if count != self._count:
            self._count = count
            self._refresh_summary()
            self.update()

    @override
    def enterEvent(self, event: QEnterEvent) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    @override
    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    @override
    def paintEvent(self, _e: QPaintEvent) -> None:
        dark = isDarkTheme()
        rect = self.rect()
        pressed = self.isDown()
        focused = self.hasFocus()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            channel = 255 if dark else 0
            alpha = 0
            if self._selected:
                if pressed:
                    alpha = 15 if dark else 9
                elif self._hovered:
                    alpha = 25
                else:
                    alpha = 17
            elif pressed:
                alpha = 9 if dark else 6
            elif self._hovered:
                alpha = 12

            if alpha:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(channel, channel, channel, alpha))
                painter.drawRoundedRect(QRectF(rect).adjusted(1, 1, -1, -1), 6.0, 6.0)

            if focused:
                painter.setPen(QPen(themeColor(), 1.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(QRectF(rect).adjusted(1.0, 1.0, -1.0, -1.0), 6.0, 6.0)

            if self._selected:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(themeColor())
                indicator_height = 10.0 if pressed else 16.0
                indicator = QRectF(2.0, rect.center().y() - indicator_height / 2.0, 3.0, indicator_height)
                painter.drawRoundedRect(indicator, 1.5, 1.5)

            icon_rect = QRectF(12.0, rect.center().y() - 8.0, 16.0, 16.0)
            opacity = 0.36 if not self.isEnabled() else (0.72 if pressed else 1.0)
            painter.setOpacity(opacity)
            FluentIcon.SETTING.render(painter, icon_rect)

            fg = QColor("#ffffff" if dark else "#1a1a1a")
            painter.setPen(fg)
            painter.setFont(self.font())
            right_pad = (_badge_width(self.font(), self._count) + 18) if self._count else 10
            text_rect = QRect(36, 0, max(0, rect.width() - 36 - right_pad), rect.height())
            elided = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, text_rect.width())
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)
            painter.setOpacity(1.0)

            if self._count:
                _paint_count(painter, rect, self._count)
