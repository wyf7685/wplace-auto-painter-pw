from collections.abc import Callable
from typing import override

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget
from qfluentwidgets import SimpleCardWidget
lazy from PySide6.QtCore import Qt
lazy from PySide6.QtGui import QColor, QFont, QPainter, QPaintEvent
lazy from PySide6.QtWidgets import QFrame, QHBoxLayout
lazy from qfluentwidgets import (
    CaptionLabel,
    FluentIcon,
    PrimaryPushButton,
    PushButton,
    TransparentPushButton,
)

lazy from app.i18n import tr
lazy from app.log import logger

lazy from .. import colors
lazy from ..runtime import RuntimeState, can_stop, runtime_active
lazy from ..theme import ThemeContext, bind_theme, current_theme, set_label_color

_STATE_TONES: dict[RuntimeState, colors.SemanticTone] = {
    "running": "success",
    "stopping": "warning",
    "error": "error",
    "stopped": "neutral",
}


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


def _create_divider(parent: QWidget) -> QFrame:
    divider = QFrame(parent)
    divider.setObjectName("toolRowDivider")
    divider.setFixedSize(1, 18)
    return divider


class ToolRowWidget(SimpleCardWidget):
    state_changed = Signal(str)

    def __init__(
        self,
        parent: QWidget,
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        on_save: Callable[[], None],
        on_exit: Callable[[], None],
    ) -> None:
        super().__init__(parent)
        self._runtime_state: RuntimeState = "stopped"
        self.setObjectName("ToolRowCard")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(8)

        self.start_btn = PrimaryPushButton(FluentIcon.PLAY, "", self)
        self.stop_btn = PushButton(FluentIcon.PAUSE, "", self)
        self.stop_btn.setEnabled(False)
        self.save_btn = PushButton(FluentIcon.SAVE, "", self)
        self.exit_btn = TransparentPushButton(FluentIcon.POWER_BUTTON, "", self)

        self._status_pill = QFrame(self)
        self._status_pill.setObjectName("runtimeStatusPill")
        pill_layout = QHBoxLayout(self._status_pill)
        pill_layout.setContentsMargins(10, 4, 10, 4)
        pill_layout.setSpacing(6)
        self._status_dot = _StatusDot(self._status_pill)
        self.status_label = CaptionLabel(self._status_pill)
        self.retranslate()
        status_font = self.status_label.font()
        status_font.setWeight(QFont.Weight.DemiBold)
        self.status_label.setFont(status_font)
        pill_layout.addWidget(self._status_dot, alignment=Qt.AlignmentFlag.AlignVCenter)
        pill_layout.addWidget(self.status_label, alignment=Qt.AlignmentFlag.AlignVCenter)

        self._left_divider = _create_divider(self)
        self._right_divider = _create_divider(self)

        self.start_btn.clicked.connect(on_start)
        self.stop_btn.clicked.connect(on_stop)
        self.save_btn.clicked.connect(on_save)

        def exit_clicked() -> None:
            logger.info("User clicked GUI exit button")
            on_exit()

        self.exit_btn.clicked.connect(exit_clicked)

        layout.addWidget(self.start_btn)
        layout.addWidget(self.stop_btn)
        layout.addWidget(self._left_divider, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.save_btn)
        layout.addStretch(1)
        layout.addWidget(self._status_pill, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self._right_divider, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.exit_btn)

        self.state_changed.connect(self.set_runtime_state)
        bind_theme(self)

    def retranslate(self) -> None:
        self.start_btn.setText(tr("main.action.start"))
        self.stop_btn.setText(tr("main.action.stop"))
        self.save_btn.setText(tr("main.action.save_config"))
        self.exit_btn.setText(tr("main.action.exit"))
        self._refresh_status_text()

    def _refresh_status_text(self) -> None:
        state = self._runtime_state
        self.status_label.setText(tr("main.status", state=tr(f"runtime.state.{state}", state=state)))

    def _apply_theme(self, theme: ThemeContext) -> None:
        divider_color = theme.color(colors.DIVIDER)
        for divider in (self._left_divider, self._right_divider):
            divider.setStyleSheet(f"QFrame#toolRowDivider {{ background-color: {divider_color}; border: none; }}")
        self._apply_status_style(theme)

    def _apply_status_style(self, theme: ThemeContext) -> None:
        palette = colors.PILLS[_STATE_TONES.get(self._runtime_state, "neutral")]
        bg = theme.color(palette.bg)
        self._status_pill.setStyleSheet(
            f"QFrame#runtimeStatusPill {{ background-color: {bg}; border-radius: 11px; border: none; }}"
        )
        set_label_color(self.status_label, palette.fg)
        self._status_dot.set_color(theme.color(palette.dot))

    def set_runtime_state(self, state: RuntimeState) -> None:
        self._runtime_state = state
        self.start_btn.setEnabled(not runtime_active(state))
        self.stop_btn.setEnabled(can_stop(state))
        self._refresh_status_text()
        self._apply_status_style(current_theme())
