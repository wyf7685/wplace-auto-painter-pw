from collections.abc import Callable

lazy from PySide6.QtCore import Qt, QUrl
lazy from PySide6.QtGui import QDesktopServices, QIcon
lazy from PySide6.QtWidgets import QMessageBox, QSystemTrayIcon
lazy from qfluentwidgets import InfoBar, InfoBarPosition

lazy from app.config import GlobalConfig
lazy from app.const import APP_NAME, GLOBAL_CONFIG_FILE, REPOSITORY_RELEASES_URL
lazy from app.exception import ConfigError
lazy from app.i18n import tr
lazy from app.log import logger

lazy from .auto_update import AutoUpdateScheduler
lazy from .config.persistence import SaveResult
lazy from .configuration_actions import ConfigurationActions, Confirmation
lazy from .logging import LogBridge
lazy from .main_window import MainWindow
lazy from .runtime import TaskRuntime
lazy from .state import GUIState
lazy from .tray_icon import AppTrayIcon
lazy from .update_controller import GuiUpdateController


class Controller:
    def __init__(
        self,
        *,
        icon: QIcon,
        bridge: LogBridge,
        runtime: TaskRuntime,
        updater: GuiUpdateController,
        scheduler: AutoUpdateScheduler,
        tray_available: bool,
        on_exit: Callable[[str], None],
    ) -> None:
        self.runtime = runtime
        self.updater = updater
        self._scheduler = scheduler
        self._on_exit = on_exit
        self._tray_available = tray_available
        self._tray_hint_shown = False
        self.window = MainWindow(
            icon,
            latest_log_sequence=bridge.latest_sequence,
            on_start=lambda: self.actions.start(),
            on_stop=self.stop_runtime,
            on_save=lambda: self.actions.save(),
            on_update=self.handle_update_action,
            on_exit=lambda: self.actions.exit("window"),
        )
        self.actions = ConfigurationActions(self.window.config_editor, runtime, updater, self)
        self.window.config_editor.config_saved.connect(self._sync_auto_update_checks)
        self.window.set_close_to_tray(tray_available)
        self.window.hidden_to_tray.connect(self._show_tray_hint)
        bridge.connect_receiver(self.window.append_log)
        runtime.signals.state_changed.connect(self._handle_runtime_state)
        runtime.signals.config_error_occurred.connect(self.handle_config_error)
        runtime.signals.user_failed.connect(self._handle_user_failure)
        updater.state_changed.connect(self.window.set_update_state)
        updater.progress_changed.connect(self.window.set_update_progress)
        updater.error_occurred.connect(self._handle_update_error)
        updater.restart_requested.connect(self.actions.restart_for_update)
        self.tray = AppTrayIcon(icon, parent=self.window)
        self.tray.setToolTip(APP_NAME)
        self.tray.setup_menu(
            on_show=self.window.show_main_window,
            on_start=self.actions.start,
            on_stop=self.stop_runtime,
            on_exit=lambda: self.actions.exit("tray"),
        )

    def start(self) -> None:
        if self._tray_available:
            self.tray.show()
        self.window.show_main_window()
        self.updater.emit_current_state()
        self._sync_auto_update_checks()

    def close(self) -> None:
        self.tray.hide()
        self.window.config_editor.finish_pending_save()
        self._scheduler.stop()
        self.window.allow_exit()
        self.window.close()
        self.window.deleteLater()

    @staticmethod
    def _auto_update_check_enabled() -> bool:
        try:
            return GlobalConfig.load().check_update
        except FileNotFoundError:
            return bool(GlobalConfig.model_fields["check_update"].default)
        except Exception:
            logger.exception(
                "Failed to read automatic update setting; config_file={!s}; disabling automatic update checks",
                GLOBAL_CONFIG_FILE,
            )
            return False

    def _sync_auto_update_checks(self) -> None:
        self._scheduler.sync(self._auto_update_check_enabled())

    @staticmethod
    def _desktop_notifications_enabled() -> bool:
        try:
            return not GlobalConfig.load().disable_notifications
        except Exception:
            logger.exception(
                "Failed to read desktop notification setting; config_file={!s}; keeping notifications enabled",
                GLOBAL_CONFIG_FILE,
            )
            return True

    def _show_tray_message(self, message: str, icon: QSystemTrayIcon.MessageIcon, timeout: int) -> bool:
        if not self._tray_available or not self._desktop_notifications_enabled():
            return False
        self.tray.showMessage(APP_NAME, message, icon, timeout)
        return True

    def _handle_runtime_state(self, state: str) -> None:
        self.window.set_runtime_state(state)
        self.tray.set_runtime_state(state)
        if state == "error" and not self.window.isVisible():
            self._show_tray_message(
                tr("controller.runtime.failed"),
                QSystemTrayIcon.MessageIcon.Warning,
                10000,
            )

    def _handle_user_failure(self, identifier: str) -> None:
        message = tr("controller.runtime.user_failed", identifier=identifier)
        if not self.window.isVisible():
            self._show_tray_message(message, QSystemTrayIcon.MessageIcon.Warning, 10000)
            return
        InfoBar.warning(
            tr("controller.runtime.title"),
            message,
            orient=Qt.Orientation.Horizontal,
            position=InfoBarPosition.TOP,
            duration=10000,
            parent=self.window,
        )

    def _show_tray_hint(self) -> None:
        if not self._tray_hint_shown:
            self._tray_hint_shown = self._show_tray_message(
                tr("tray.background_hint"), QSystemTrayIcon.MessageIcon.Information, 5000
            )

    def _handle_update_error(self, detail: str) -> None:
        InfoBar.error(
            tr("update.error.title"),
            tr("update.error.content", detail=detail),
            orient=Qt.Orientation.Horizontal,
            position=InfoBarPosition.TOP,
            duration=10000,
            parent=self.window,
        )

    def handle_update_action(self) -> None:
        match self.updater.state:
            case "unsupported":
                QDesktopServices.openUrl(QUrl(REPOSITORY_RELEASES_URL))
            case "idle" | "current" | "error":
                self.updater.check(notify_errors=True)
            case "available":
                self.updater.download()
            case "ready":
                self.actions.install_update()

    def show_update_blocked(self) -> None:
        InfoBar.warning(
            tr("controller.update_blocked.title"),
            tr("controller.update_blocked.content"),
            orient=Qt.Orientation.Horizontal,
            position=InfoBarPosition.TOP,
            duration=5000,
            parent=self.window,
        )

    def handle_config_error(self, exc: ConfigError) -> None:
        logger.opt(exception=exc).error(
            "GUI received runtime configuration error; config_file={!s}, runtime_running={}, window_visible={}; "
            "opening configuration editor",
            GLOBAL_CONFIG_FILE,
            self.runtime.is_running,
            self.window.isVisible(),
        )
        logger.info("Please turn to GlobalConfig tab to fix the error and save before restart.")
        if not self.window.isVisible():
            self.window.show_main_window()
        self.window.goto_config_page()
        InfoBar.error(
            tr("controller.config_error.title"),
            tr("controller.config_error.content", detail=str(exc)),
            orient=Qt.Orientation.Horizontal,
            position=InfoBarPosition.TOP,
            duration=10000,
            parent=self.window,
        )

    def show_start_error(self, result: SaveResult) -> None:
        if not self.window.isVisible():
            self.window.show_main_window()
        self.window.goto_config_page()
        InfoBar.warning(
            tr("controller.invalid_config.title"),
            result.error or tr("controller.invalid_config.content"),
            orient=Qt.Orientation.Horizontal,
            position=InfoBarPosition.TOP,
            duration=-1,
            parent=self.window,
        )
        self.window.config_editor.focus_save_error(result)

    def show_logs(self, started: bool) -> None:
        if not started:
            InfoBar.info(
                tr("controller.runtime.title"),
                tr("controller.runtime.already_running"),
                orient=Qt.Orientation.Horizontal,
                position=InfoBarPosition.TOP,
                duration=5000,
                parent=self.window,
            )
        self.window.goto_logs_page()

    def stop_runtime(self) -> None:
        if self.runtime.is_running:
            self._handle_runtime_state("stopping")
            self.runtime.stop()

    def show_busy(self) -> None:
        if not self.window.isVisible():
            self.window.show_main_window()
        InfoBar.info(
            tr("config.unsaved.title"),
            tr("config.save.busy"),
            orient=Qt.Orientation.Horizontal,
            position=InfoBarPosition.TOP,
            duration=5000,
            parent=self.window,
        )

    def confirm_unsaved(self, callback: Callable[[Confirmation], None]) -> None:
        self.window.show_main_window()
        self.window.goto_config_page()
        dialog = QMessageBox(
            QMessageBox.Icon.Question,
            tr("config.unsaved.title"),
            tr("config.unsaved.content"),
            parent=self.window,
        )
        for button, key in (
            (QMessageBox.StandardButton.Save, "config.unsaved.save"),
            (QMessageBox.StandardButton.Discard, "config.unsaved.discard"),
            (QMessageBox.StandardButton.Cancel, "config.unsaved.cancel"),
        ):
            dialog.addButton(button).setText(tr(key))
        dialog.setDefaultButton(QMessageBox.StandardButton.Save)
        dialog.setEscapeButton(QMessageBox.StandardButton.Cancel)

        def finish_dialog(_result: int) -> None:
            clicked = dialog.clickedButton()
            choice = dialog.standardButton(clicked) if clicked is not None else QMessageBox.StandardButton.Cancel
            dialog.deleteLater()
            if choice == QMessageBox.StandardButton.Save:
                callback("save")
            elif choice == QMessageBox.StandardButton.Discard:
                callback("discard")
            else:
                callback("cancel")

        dialog.finished.connect(finish_dialog)
        dialog.open()

    def accept_exit(self, source: str) -> None:
        self.window.allow_exit()
        self._on_exit(source)

    def save_gui_state(self) -> None:
        self.window.update_state()
        GUIState.save()
