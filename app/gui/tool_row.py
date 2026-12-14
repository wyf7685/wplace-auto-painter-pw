lazy from collections.abc import Callable

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget
lazy from PySide6.QtWidgets import QHBoxLayout
lazy from qfluentwidgets import CaptionLabel, PrimaryPushButton, PushButton

lazy from app.i18n import tr
lazy from app.log import logger

lazy from .runtime import RuntimeState, can_stop, runtime_active
lazy from .sticker import PixelStickerWidget


class ToolRowWidget(QWidget):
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
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.start_btn = PrimaryPushButton(tr("main.action.start"))
        self.stop_btn = PushButton(tr("main.action.stop"))
        self.stop_btn.setEnabled(False)
        self.save_btn = PushButton(tr("main.action.save_config"))
        self.exit_btn = PushButton(tr("main.action.exit"))
        self.sticker = PixelStickerWidget(self, size=28)
        self.status_label = CaptionLabel(tr("main.status", state=tr("runtime.state.stopped")))

        self.start_btn.clicked.connect(on_start)
        self.stop_btn.clicked.connect(on_stop)
        self.save_btn.clicked.connect(on_save)

        def exit_clicked() -> None:
            logger.info("User clicked GUI exit button")
            on_exit()

        self.exit_btn.clicked.connect(exit_clicked)

        layout.addWidget(self.start_btn)
        layout.addWidget(self.stop_btn)
        layout.addWidget(self.save_btn)
        layout.addWidget(self.exit_btn)
        layout.addStretch()
        layout.addWidget(self.sticker)
        layout.addWidget(self.status_label)

        self.state_changed.connect(self.set_runtime_state)

    def set_runtime_state(self, state: RuntimeState) -> None:
        self.start_btn.setEnabled(not runtime_active(state))
        self.stop_btn.setEnabled(can_stop(state))
        self.sticker.set_runtime_state(state)
        self.status_label.setText(tr("main.status", state=tr(f"runtime.state.{state}", state=state)))
