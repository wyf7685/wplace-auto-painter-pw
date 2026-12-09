import sys
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import NoReturn, override

from PySide6.QtCore import QObject
lazy from PySide6.QtCore import QEvent, QLockFile, Qt, QTimer, QUrl
lazy from PySide6.QtGui import QColor, QDesktopServices, QIcon, QPixmap
lazy from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon
lazy from qfluentwidgets import InfoBar, InfoBarPosition, Theme, setTheme

lazy from app.config import Config
lazy from app.const import APP_NAME, CONFIG_FILE, DATA_DIR, REPOSITORY_RELEASES_URL, assets
lazy from app.exception import ConfigError
lazy from app.i18n import tr
lazy from app.log import logger
lazy from app.version import get_version_display

lazy from .config.persistence import SaveResult
lazy from .logging import LogBridge
lazy from .main_window import MainWindow
lazy from .runtime import TaskRuntime
lazy from .state import GUIState
lazy from .tray_icon import AppTrayIcon
lazy from .update_controller import GuiUpdateController

UPDATE_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000


class _ApplicationAlreadyRunning(RuntimeError):
    pass


class _StartupPaintFilter(QObject):
    def __init__(self, window: MainWindow, marks: list[tuple[str, float]]) -> None:
        super().__init__(window)
        self.window = window
        self.marks = marks

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.window and event.type() == QEvent.Type.Paint:
            self.marks.append(("first_window_paint", perf_counter()))
            self.window.removeEventFilter(self)
            QTimer.singleShot(0, self._report)
        return False

    def _report(self) -> None:
        first = self.marks[0][1]
        stages = ", ".join(
            f"{name}={(timestamp - previous) * 1000:.0f}ms"
            for (name, timestamp), (_, previous) in zip(self.marks[1:], self.marks, strict=False)
        )
        painted_at = next(timestamp for name, timestamp in self.marks if name == "first_window_paint")
        logger.info(f"Startup timing: {stages}; python_to_first_paint={(painted_at - first) * 1000:.0f}ms")


class Controller:
    def __init__(self, ready_file: Path | None = None, startup_marks: list[tuple[str, float]] | None = None) -> None:
        self.app = QApplication(sys.argv)
        self.app.setQuitOnLastWindowClosed(False)
        self.app.setStyle("Fusion")
        if startup_marks is not None:
            startup_marks.append(("qt_application", perf_counter()))
        self._ready_file = ready_file
        self._tray_hint_shown = False
        self._update_exit_preapproved = False
        self._pending_action: str | None = None
        self._confirmation_dialog: QMessageBox | None = None
        self._exit_source = "event_loop"
        self._startup_paint_filter: _StartupPaintFilter | None = None

        self._instance_lock = QLockFile(str(DATA_DIR / f".{APP_NAME}.lock"))
        if not self._instance_lock.tryLock(0):
            QMessageBox.information(None, APP_NAME, tr("controller.already_running"))
            raise _ApplicationAlreadyRunning

        setTheme(Theme.AUTO)

        self.icon = self._load_icon()
        self.bridge = LogBridge()
        self.bridge.start()
        self.runtime = TaskRuntime()
        self.updater = GuiUpdateController()
        self._update_timer = QTimer(self.app)
        self._update_timer.setInterval(UPDATE_CHECK_INTERVAL_MS)
        self._update_timer.timeout.connect(self._automatic_update_check)
        self._initial_update_timer = QTimer(self.app)
        self._initial_update_timer.setSingleShot(True)
        self._initial_update_timer.setInterval(1000)
        self._initial_update_timer.timeout.connect(self._automatic_update_check)
        self.window = MainWindow(
            self.icon,
            latest_log_sequence=self.bridge.latest_sequence,
            on_start=self.start_runtime,
            on_stop=self.stop_runtime,
            on_save=self.save_config,
            on_update=self.handle_update_action,
            on_exit=lambda: self.exit_app(source="window"),
        )
        self.window.config_editor.config_saved.connect(self._sync_auto_update_checks)
        if startup_marks is not None:
            startup_marks.append(("window_construction", perf_counter()))
            self._startup_paint_filter = _StartupPaintFilter(self.window, startup_marks)
            self.window.installEventFilter(self._startup_paint_filter)
        self.tray = AppTrayIcon(self.icon, parent=self.app)
        self._tray_available = QSystemTrayIcon.isSystemTrayAvailable()
        self.window.set_close_to_tray(self._tray_available)
        self.window.hidden_to_tray.connect(self._show_tray_hint)

        self.bridge.connect_receiver(self.window.append_log)
        self.runtime.signals.state_changed.connect(self._handle_runtime_state)
        self.runtime.signals.config_error_occurred.connect(self.handle_config_error)
        self.runtime.signals.user_failed.connect(self._handle_user_failure)
        self.updater.state_changed.connect(self.window.set_update_state)
        self.updater.progress_changed.connect(self.window.set_update_progress)
        self.updater.error_occurred.connect(self._handle_update_error)
        self.updater.restart_requested.connect(lambda: self.exit_app(source="update_restart"))
        self.app.aboutToQuit.connect(self.save_gui_state)
        self.tray.setToolTip(APP_NAME)
        self.tray.setup_menu(
            on_show=self.window.show_main_window,
            on_start=self.start_runtime,
            on_stop=self.stop_runtime,
            on_exit=lambda: self.exit_app(source="tray"),
        )
        if startup_marks is not None:
            startup_marks.append(("controller_ready", perf_counter()))

    def run(self) -> NoReturn:
        logger.opt(colors=True).info(f"Starting GUI (version=<c>{get_version_display()}</>)")
        if self._tray_available:
            self.tray.show()
        self.window.show_main_window()
        if self._startup_paint_filter is not None:
            self._startup_paint_filter.marks.append(("show_returned", perf_counter()))
        self.updater.emit_current_state()
        if self._ready_file is not None:
            QTimer.singleShot(0, self._mark_update_ready)
        QTimer.singleShot(250, self.updater.cleanup_old_helpers)
        self._sync_auto_update_checks()

        exit_code = self.app.exec()
        self.tray.hide()
        self.tray.deleteLater()
        self.runtime.stop()
        self.runtime.join(timeout=10)
        self.bridge.stop()
        self._instance_lock.unlock()
        logger.info("GUI exited; exit_code={}, source={}", exit_code, self._exit_source)
        sys.exit(exit_code)

    @staticmethod
    def _load_icon() -> QIcon:
        if assets.icon.is_file():
            return QIcon(str(assets.icon))

        pixmap = QPixmap(16, 16)
        pixmap.fill(QColor(0, 120, 215))
        return QIcon(pixmap)

    @staticmethod
    def _auto_update_check_enabled() -> bool:
        try:
            return Config.load().check_update
        except FileNotFoundError:
            return bool(Config.model_fields["check_update"].default)
        except Exception:
            logger.exception(
                "Failed to read automatic update setting; config_file={!s}; disabling automatic update checks",
                CONFIG_FILE,
            )
            return False

    def _sync_auto_update_checks(self) -> None:
        if not self._auto_update_check_enabled():
            self._initial_update_timer.stop()
            self._update_timer.stop()
        elif not self._update_timer.isActive():
            self._initial_update_timer.start()
            self._update_timer.start()

    def _automatic_update_check(self) -> None:
        if self._update_timer.isActive() and self.updater.state in {"idle", "current", "error"}:
            self.updater.check(notify_errors=False)

    def _mark_update_ready(self) -> None:
        ready_file = self._ready_file
        if ready_file is None:
            return
        try:
            ready_file.parent.mkdir(parents=True, exist_ok=True)
            ready_file.write_text("ready\n", encoding="utf-8")
        except OSError:
            logger.exception(
                "Failed to report updated application readiness; ready_file={!s}, app_version={}; exiting with code 1",
                ready_file,
                get_version_display(),
            )
            self._exit_source = "update_readiness_failure"
            self.app.exit(1)

    @staticmethod
    def _desktop_notifications_enabled() -> bool:
        try:
            return not Config.load().disable_notifications
        except Exception:
            logger.exception(
                "Failed to read desktop notification setting; config_file={!s}; keeping notifications enabled",
                CONFIG_FILE,
            )
            return True

    def _show_tray_message(
        self,
        message: str,
        icon: QSystemTrayIcon.MessageIcon,
        timeout: int,
    ) -> bool:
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
            self._show_tray_message(
                message,
                QSystemTrayIcon.MessageIcon.Warning,
                10000,
            )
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
        if self._tray_hint_shown:
            return
        self._tray_hint_shown = self._show_tray_message(
            tr("tray.background_hint"),
            QSystemTrayIcon.MessageIcon.Information,
            5000,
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
                if self.runtime.is_running:
                    InfoBar.warning(
                        tr("controller.update_blocked.title"),
                        tr("controller.update_blocked.content"),
                        orient=Qt.Orientation.Horizontal,
                        position=InfoBarPosition.TOP,
                        duration=5000,
                        parent=self.window,
                    )
                    return
                self._install_update()

    def _install_update(self) -> None:
        if self._configuration_action_busy():
            self._show_configuration_busy()
            self.updater.emit_current_state()
            return

        self._pending_action = "update"

        def finish_confirmation(accepted: bool) -> None:
            if self._pending_action != "update":
                return
            self._pending_action = None
            if not accepted:
                self.updater.emit_current_state()
                return

            self._update_exit_preapproved = True
            try:
                self.updater.install()
            finally:
                if self.updater.state != "applying":
                    self._update_exit_preapproved = False

        self._confirm_unsaved_changes(finish_confirmation)

    def handle_config_error(self, exc: ConfigError) -> None:
        logger.opt(exception=exc).error(
            "GUI received runtime configuration error; config_file={!s}, runtime_running={}, window_visible={}; "
            "opening configuration editor",
            CONFIG_FILE,
            self.runtime.is_running,
            self.window.isVisible(),
        )
        logger.info("Please turn to Config tab to fix the error and save before restart.")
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

    def start_runtime(self) -> None:
        if self._configuration_action_busy():
            self._show_configuration_busy()
            return

        self._pending_action = "start"
        editor = self.window.config_editor

        def finish_save(result: SaveResult) -> None:
            if self._pending_action != "start":
                return
            self._pending_action = None
            if not result.success:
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
                editor.focus_save_error(result)
                return
            if not self.runtime.start():
                InfoBar.info(
                    tr("controller.runtime.title"),
                    tr("controller.runtime.already_running"),
                    orient=Qt.Orientation.Horizontal,
                    position=InfoBarPosition.TOP,
                    duration=5000,
                    parent=self.window,
                )
            self.window.goto_logs_page()

        editor.request_save(finish_save, show_message=False)

    def stop_runtime(self) -> None:
        if not self.runtime.is_running:
            return
        self.window.set_runtime_state("stopping")
        self.tray.set_runtime_state("stopping")
        self.runtime.stop()

    def save_config(self) -> None:
        if self._configuration_action_busy():
            self._show_configuration_busy()
            return
        self.window.config_editor.request_save(show_message=True)

    def _configuration_action_busy(self) -> bool:
        pending_action = getattr(self, "_pending_action", None)
        editor = getattr(getattr(self, "window", None), "config_editor", None)
        return pending_action is not None or (editor is not None and editor.is_saving)

    def _show_configuration_busy(self) -> None:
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

    def _confirm_unsaved_changes(self, callback: Callable[[bool], None]) -> None:
        editor = self.window.config_editor
        if not editor.has_unsaved_changes():
            callback(True)
            return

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
        self._confirmation_dialog = dialog

        def finish_dialog(_result: int) -> None:
            if self._confirmation_dialog is not dialog:
                return
            self._confirmation_dialog = None
            clicked_button = dialog.clickedButton()
            choice = (
                dialog.standardButton(clicked_button)
                if clicked_button is not None
                else QMessageBox.StandardButton.Cancel
            )
            dialog.deleteLater()
            if choice == QMessageBox.StandardButton.Save:

                def finish_save(result: SaveResult) -> None:
                    if not result.success:
                        editor.focus_save_error(result)
                    callback(result.success)

                editor.request_save(finish_save, show_message=True)
            else:
                callback(choice == QMessageBox.StandardButton.Discard)

        dialog.finished.connect(finish_dialog)
        dialog.open()

    def exit_app(self, *, source: str = "application") -> None:
        logger.info("GUI exit requested; source={}, update_preapproved={}", source, self._update_exit_preapproved)
        if self._configuration_action_busy():
            self._update_exit_preapproved = False
            logger.info("GUI exit blocked by configuration operation; source={}", source)
            self._show_configuration_busy()
            return

        if self._update_exit_preapproved:
            self._update_exit_preapproved = False
            self._accept_exit(source)
            return

        self._pending_action = "exit"

        def finish_confirmation(accepted: bool) -> None:
            if self._pending_action != "exit":
                return
            self._pending_action = None
            if not accepted:
                logger.info("GUI exit blocked by unsaved configuration; source={}", source)
                return
            self._accept_exit(source)

        self._confirm_unsaved_changes(finish_confirmation)

    def _accept_exit(self, source: str) -> None:
        self._exit_source = source
        logger.info("GUI exit accepted; source={}; stopping runtime and quitting application", source)
        self.runtime.stop()
        self.window.allow_exit()
        self.app.quit()

    def save_gui_state(self) -> None:
        self.window.update_state()
        GUIState.save()


def run_gui(ready_file: Path | None = None, startup_marks: list[tuple[str, float]] | None = None) -> NoReturn:
    try:
        Controller(ready_file, startup_marks).run()
    except _ApplicationAlreadyRunning:
        logger.info(
            "Skipping GUI startup because another instance holds the application lock; lock_file={!s}, ready_file={!s}",
            DATA_DIR / f".{APP_NAME}.lock",
            ready_file,
        )
        sys.exit(0)
    except Exception:
        logger.opt(exception=True).critical(
            "Unhandled exception in GUI; app_version={}, platform={}, ready_file={!s}, startup_stage={}; "
            "exiting with code 1",
            get_version_display(),
            sys.platform,
            ready_file,
            startup_marks[-1][0] if startup_marks else "unknown",
        )
        sys.exit(1)
