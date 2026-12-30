from collections.abc import Callable

from PySide6.QtWidgets import QSystemTrayIcon
lazy from qfluentwidgets import Action, FluentIcon, SystemTrayMenu

lazy from app.i18n import tr
lazy from app.log import logger

lazy from ..runtime import RuntimeState, can_stop, runtime_active


class AppTrayIcon(QSystemTrayIcon):
    _on_show: Callable[[], None] = staticmethod(lambda: None)

    def setup_menu(
        self,
        on_show: Callable[[], None],
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        on_exit: Callable[[], None],
    ) -> None:
        self._on_show = on_show

        menu = SystemTrayMenu()
        self._show_action = Action(FluentIcon.APPLICATION, "")
        self.start_action = Action(FluentIcon.PLAY, "")
        self.stop_action = Action(FluentIcon.PAUSE, "")
        self._exit_action = Action(FluentIcon.POWER_BUTTON, "")
        self.retranslate()
        self._show_action.triggered.connect(on_show)
        menu.addAction(self._show_action)

        self.start_action.triggered.connect(on_start)
        menu.addAction(self.start_action)

        self.stop_action.triggered.connect(on_stop)
        menu.addAction(self.stop_action)

        menu.addSeparator()

        def exit_triggered() -> None:
            logger.info("User triggered tray exit action")
            on_exit()

        self._exit_action.triggered.connect(exit_triggered)
        menu.addAction(self._exit_action)
        self.setContextMenu(menu)
        self.set_runtime_state(RuntimeState.STOPPED)
        self.activated.connect(self._on_activated)

    def retranslate(self) -> None:
        self._show_action.setText(tr("tray.open"))
        self.start_action.setText(tr("tray.start"))
        self.stop_action.setText(tr("tray.stop"))
        self._exit_action.setText(tr("tray.exit"))

    def set_runtime_state(self, state: RuntimeState) -> None:
        self.start_action.setEnabled(not runtime_active(state))
        self.stop_action.setEnabled(can_stop(state))

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._on_show()
