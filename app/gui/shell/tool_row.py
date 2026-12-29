from collections.abc import Callable

from PySide6.QtWidgets import QWidget
from qfluentwidgets import SimpleCardWidget
lazy from PySide6.QtCore import Qt
lazy from PySide6.QtWidgets import QFrame, QHBoxLayout
lazy from qfluentwidgets import (
    ComboBox,
    FluentIcon,
    PrimaryPushButton,
    PushButton,
    TransparentPushButton,
)

lazy from app.i18n import tr
lazy from app.log import logger

from ..signals import TypedSignal
lazy from ..runtime import RUN_MODES, RuntimeState, can_stop, runtime_active
lazy from ..theme import ThemeContext, bind_theme, colors
lazy from ..widgets import StatusPill

_STATE_TONES: dict[RuntimeState, colors.SemanticTone] = {
    "running": "success",
    "stopping": "warning",
    "error": "error",
    "stopped": "neutral",
}


def _create_divider(parent: QWidget) -> QFrame:
    divider = QFrame(parent)
    divider.setObjectName("toolRowDivider")
    divider.setFixedSize(1, 18)
    return divider


class ToolRowWidget(SimpleCardWidget):
    state_changed = TypedSignal["RuntimeState"]()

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

        self.mode_selector = ComboBox(self)
        for mode in RUN_MODES:
            self.mode_selector.addItem(tr(f"album.mode.{mode}"))
        self.mode_selector.hide()
        self.start_btn = PrimaryPushButton(FluentIcon.PLAY, "", self)
        self.stop_btn = PushButton(FluentIcon.PAUSE, "", self)
        self.stop_btn.setEnabled(False)
        self.save_btn = PushButton(FluentIcon.SAVE, "", self)
        self.exit_btn = TransparentPushButton(FluentIcon.POWER_BUTTON, "", self)

        self._status_pill = StatusPill(self, show_dot=True)
        self.status_label = self._status_pill.label
        self.retranslate()

        self._left_divider = _create_divider(self)
        self._right_divider = _create_divider(self)

        self.start_btn.clicked.connect(on_start)
        self.stop_btn.clicked.connect(on_stop)
        self.save_btn.clicked.connect(on_save)

        def exit_clicked() -> None:
            logger.info("User clicked GUI exit button")
            on_exit()

        self.exit_btn.clicked.connect(exit_clicked)

        layout.addWidget(self.mode_selector)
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
        for index, mode in enumerate(RUN_MODES):
            self.mode_selector.setItemText(index, tr(f"album.mode.{mode}"))
        mode_label = tr("album.mode.label")
        self.mode_selector.setAccessibleName(mode_label)
        self.mode_selector.setToolTip(mode_label)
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

    def set_runtime_state(self, state: RuntimeState) -> None:
        self._runtime_state = state
        self.start_btn.setEnabled(not runtime_active(state))
        self.stop_btn.setEnabled(can_stop(state))
        self._refresh_status_text()
        self._status_pill.set_tone(_STATE_TONES.get(state, "neutral"))
