from collections.abc import Callable

lazy from PySide6.QtCore import QCoreApplication, QEvent, Qt
lazy from PySide6.QtGui import QIcon
lazy from PySide6.QtWidgets import QSystemTrayIcon
lazy from qfluentwidgets import InfoBar, InfoBarPosition

lazy from app.config import GlobalConfig
lazy from app.const import APP_NAME, GLOBAL_CONFIG_FILE
lazy from app.exception import ConfigError
lazy from app.i18n import lang, tr
lazy from app.log import logger
lazy from app.wplace.album.progress import UserRunSnapshot

lazy from .config import SaveResult
lazy from .configuration_actions import ConfigurationActions, Confirmation
lazy from .configuration_coordinator import ConfigurationCoordinator
lazy from .logging import LogBridge
lazy from .runtime import RunMode, RuntimeState, TaskRuntime
lazy from .shell import AppTrayIcon, MainWindow
lazy from .state import GUIState
lazy from .theme import apply_configured_theme
lazy from .update import AutoUpdateScheduler, GuiUpdateController, UpdateCoordinator
lazy from .widgets import UnsavedChangesDialog, retranslate_all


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
        gui_state: GUIState,
        fetch_installed_notes_on_startup: bool = False,
        on_persist_state: Callable[[], None] | None = None,
    ) -> None:
        self.runtime = runtime
        self._scheduler = scheduler
        self._on_exit = on_exit
        self._tray_available = tray_available
        self._fetch_installed_notes_on_startup = fetch_installed_notes_on_startup
        self._tray_hint_shown = False
        self._album_failures: set[str] = set()
        self.window = MainWindow(
            icon,
            window_state=gui_state.main_window,
            latest_log_sequence=bridge.latest_sequence,
            on_start=lambda: self.actions.start(),
            on_stop=runtime.stop,
            on_save=lambda: self.actions.save(),
            on_update=lambda: self.updates.handle_update_action(),
            on_exit=lambda: self.actions.exit("window"),
            on_show_release_notes=lambda installed: self.updates.show_release_notes(installed=installed),
        )
        self.configuration = ConfigurationCoordinator(self.window)
        runtime.feedback = self.configuration.feedback
        self.actions = ConfigurationActions(self.configuration, runtime, updater, self)
        if (album := self.window.album_editor) is not None:
            album.once_requested.connect(self.actions.start_album_once)
            album.save_requested.connect(self.actions.save_album)
            runtime.progress.connect(self.configuration.record_album_progress)
            runtime.progress.connect(album.set_snapshot)
            runtime.progress.connect(self._handle_progress)
        self.updates = UpdateCoordinator(
            self.window,
            updater,
            self.actions,
            self._show_tray_message,
            gui_state,
            on_persist_state=on_persist_state,
        )
        self.window.config_editor.global_config_saved.connect(self._apply_saved_preferences)
        self.window.config_editor.global_config_reloaded.connect(self._sync_language)
        self.window.set_close_to_tray(tray_available)
        self.window.hidden_to_tray.connect(self._show_tray_hint)
        bridge.connect_receiver(self.window.append_log)
        runtime.state_changed.connect(self._handle_runtime_state)
        runtime.config_error_occurred.connect(self.handle_config_error)
        runtime.user_failed.connect(self._handle_user_failure)
        self.tray = AppTrayIcon(icon, parent=self.window)
        self.tray.setToolTip(APP_NAME)
        self.tray.setup_menu(
            on_show=self.window.show_main_window,
            on_start=self.actions.start,
            on_stop=runtime.stop,
            on_exit=lambda: self.actions.exit("tray"),
        )

    def _apply_saved_preferences(self, language: str) -> None:
        self._sync_language(language)
        apply_configured_theme()
        self._scheduler.sync(self._auto_update_check_enabled())

    def _sync_language(self, language: str) -> None:
        if language != lang.get_language():
            lang.set_language(language)
            retranslate_all(self.window, self.tray, self.updates, self.configuration)

    def start(self) -> None:
        apply_configured_theme()
        if self._tray_available:
            self.tray.show()
        self.window.show_main_window()
        enabled = self._auto_update_check_enabled()
        self._scheduler.sync(enabled)
        self.updates.start(fetch_installed_notes=self._fetch_installed_notes_on_startup, auto_check=enabled)

    def close(self) -> None:
        self.updates.close()
        self.tray.hide()
        try:
            if self.runtime.feedback is not None:
                self.runtime.stop()
                self.runtime.join()
                # The event loop may have exited with a completed album cycle still queued.
                QCoreApplication.sendPostedEvents(self.runtime, QEvent.Type.MetaCall)
            self.configuration.shutdown()
            self.window.config_editor.shutdown()
        finally:
            self._scheduler.stop()
            self.window.allow_exit()
            self.window.close()
            self.window.deleteLater()

    @staticmethod
    def _auto_update_check_enabled() -> bool:
        try:
            return GlobalConfig.load().check_update
        except Exception:
            logger.exception(
                "Failed to read automatic update setting; config_file={!s}; disabling automatic update checks",
                GLOBAL_CONFIG_FILE,
            )
            return False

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

    def _window_backgrounded(self) -> bool:
        return not self.window.isVisible() or self.window.isMinimized()

    def _show_top_bar(self, level: str, title: str, content: str, *, duration: int = 10000) -> None:
        fn = getattr(InfoBar, level)
        fn(
            title,
            content,
            orient=Qt.Orientation.Horizontal,
            position=InfoBarPosition.TOP,
            duration=duration,
            parent=self.window,
        )

    def _handle_runtime_state(self, state: RuntimeState) -> None:
        if state is RuntimeState.RUNNING:
            self._album_failures.clear()
        self.window.set_runtime_state(state)
        self.tray.set_runtime_state(state)
        if state is RuntimeState.ERROR and self._window_backgrounded():
            self._show_tray_message(tr("controller.runtime.failed"), QSystemTrayIcon.MessageIcon.Warning, 10000)

    def _handle_progress(self, snapshot: UserRunSnapshot) -> None:
        if (
            self.runtime.request.mode is RunMode.COMBINED
            and snapshot.isolated_album_failure
            and snapshot.identifier not in self._album_failures
        ):
            self._album_failures.add(snapshot.identifier)
            self._notify_failure(tr("album.error.user", identifier=snapshot.identifier))

    def _handle_user_failure(self, identifier: str) -> None:
        message = (
            tr("album.error.user", identifier=identifier)
            if self.runtime.request.mode in (RunMode.ALBUM, "album_once")
            else tr("controller.runtime.user_failed", identifier=identifier)
        )
        self._notify_failure(message)

    def _notify_failure(self, message: str) -> None:
        if self._window_backgrounded():
            self._show_tray_message(message, QSystemTrayIcon.MessageIcon.Warning, 10000)
            return
        self._show_top_bar("warning", tr("controller.runtime.title"), message)

    def _show_tray_hint(self) -> None:
        if not self._tray_hint_shown:
            self._tray_hint_shown = self._show_tray_message(
                tr("tray.background_hint"), QSystemTrayIcon.MessageIcon.Information, 5000
            )

    def show_update_blocked(self) -> None:
        self._show_top_bar(
            "warning", tr("controller.update_blocked.title"), tr("controller.update_blocked.content"), duration=5000
        )

    def handle_config_error(self, exc: ConfigError) -> None:
        logger.opt(exception=exc).error(
            "GUI received runtime configuration error; section={}, runtime_running={}, window_visible={}; "
            "opening configuration editor",
            exc.section,
            self.runtime.is_running,
            self.window.isVisible(),
        )
        if not self.window.isVisible():
            self.window.show_main_window()
        self.window.goto_config_page()
        self._show_top_bar(
            "error", tr("controller.config_error.title"), tr("controller.config_error.content", detail=str(exc))
        )

    def show_start_error(self, result: SaveResult) -> None:
        if not self.window.isVisible():
            self.window.show_main_window()
        if result.issues and result.issues[0].path == ("album",):
            self.window.goto_album_page()
            return
        self.window.goto_config_page()
        detail = (
            result.issues[0].message
            if result.issues and not result.issues[0].path
            else tr("controller.invalid_config.content", count=len(result.issues))
        )
        self._show_top_bar("warning", tr("controller.invalid_config.title"), detail, duration=5000)
        self.window.config_editor.focus_save_error(result)

    def show_logs(self, started: bool) -> None:
        if not started and self.runtime.state is RuntimeState.ERROR:
            self._show_top_bar("error", tr("controller.runtime.title"), tr("controller.runtime.failed"))
        elif not started:
            self._show_top_bar(
                "info", tr("controller.runtime.title"), tr("controller.runtime.already_running"), duration=5000
            )
        if started and self.runtime.request.mode is not RunMode.PAINT:
            self.window.goto_album_page()
        else:
            self.window.goto_logs_page()

    def show_busy(self) -> None:
        if not self.window.isVisible():
            self.window.show_main_window()
        self._show_top_bar("info", tr("config.unsaved.title"), tr("config.save.busy"), duration=5000)

    def confirm_unsaved(self, callback: Callable[[Confirmation], None]) -> None:
        self.window.show_main_window()
        if self.window.config_editor.has_unsaved_changes():
            self.window.goto_config_page()
        else:
            self.window.goto_album_page()
        dialog = UnsavedChangesDialog(self.window, on_result=callback)
        dialog.open()

    def accept_exit(self, source: str) -> None:
        if source == "update_restart":
            self.updates.prepare_restart()
        self.window.allow_exit()
        self._on_exit(source)
