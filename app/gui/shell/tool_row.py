import contextlib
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
    isDarkTheme,
    qconfig,
)

lazy from app.i18n import tr
lazy from app.log import logger

lazy from ..runtime import RuntimeState, can_stop, runtime_active

_STATE_PALETTES: dict[str, tuple[tuple[str, str, str], tuple[str, str, str]]] = {
    # state: ((light_dot, light_fg, light_bg), (dark_dot, dark_fg, dark_bg))
    "running": (
        ("#059669", "#065f46", "rgba(16, 185, 129, 0.13)"),
        ("#34d399", "#a7f3d0", "rgba(16, 185, 129, 0.18)"),
    ),
    "stopping": (
        ("#d97706", "#92400e", "rgba(245, 158, 11, 0.14)"),
        ("#fbbf24", "#fde68a", "rgba(245, 158, 11, 0.18)"),
    ),
    "error": (
        ("#b42318", "#912018", "rgba(232, 90, 100, 0.13)"),
        ("#ff99a4", "#fecdd3", "rgba(232, 90, 100, 0.18)"),
    ),
    "stopped": (
        ("#6b7280", "#4b5563", "rgba(0, 0, 0, 0.045)"),
        ("#9ca3af", "#d1d5db", "rgba(255, 255, 255, 0.065)"),
    ),
}


class _StatusDot(QWidget):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._color = QColor("#6b7280")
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
        qconfig.themeChanged.connect(self._apply_theme)
        self.destroyed.connect(self._disconnect_theme)
        self._apply_theme()

    def retranslate(self) -> None:
        self.start_btn.setText(tr("main.action.start"))
        self.stop_btn.setText(tr("main.action.stop"))
        self.save_btn.setText(tr("main.action.save_config"))
        self.exit_btn.setText(tr("main.action.exit"))
        self._refresh_status_text()

    def _refresh_status_text(self) -> None:
        state = self._runtime_state
        self.status_label.setText(tr("main.status", state=tr(f"runtime.state.{state}", state=state)))

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._apply_theme)

    def _apply_theme(self, *_args: object) -> None:
        dark = isDarkTheme()
        light_palette, dark_palette = _STATE_PALETTES.get(self._runtime_state, _STATE_PALETTES["stopped"])
        dot, _, bg = dark_palette if dark else light_palette
        divider_color = "rgba(255, 255, 255, 0.12)" if dark else "rgba(0, 0, 0, 0.10)"
        for divider in (self._left_divider, self._right_divider):
            divider.setStyleSheet(f"QFrame#toolRowDivider {{ background-color: {divider_color}; border: none; }}")
        self._status_pill.setStyleSheet(
            f"QFrame#runtimeStatusPill {{ background-color: {bg}; border-radius: 11px; border: none; }}"
        )
        self.status_label.setTextColor(QColor(light_palette[1]), QColor(dark_palette[1]))
        self._status_dot.set_color(dot)

    def set_runtime_state(self, state: RuntimeState) -> None:
        self._runtime_state = state
        self.start_btn.setEnabled(not runtime_active(state))
        self.stop_btn.setEnabled(can_stop(state))
        self._refresh_status_text()
        self._apply_theme()
