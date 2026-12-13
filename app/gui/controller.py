from collections.abc import Callable

lazy from PySide6.QtCore import Qt, QTimer, QUrl
lazy from PySide6.QtGui import QDesktopServices, QIcon
lazy from PySide6.QtWidgets import QMessageBox, QSystemTrayIcon
lazy from qfluentwidgets import FluentIcon, InfoBar, InfoBarPosition, PushButton

lazy from app.config import GlobalConfig
lazy from app.const import APP_NAME, GLOBAL_CONFIG_FILE, REPOSITORY_RELEASES_URL
lazy from app.exception import ConfigError
lazy from app.i18n import tr
lazy from app.log import logger
lazy from app.version import UNKNOWN_VERSION, get_app_version

lazy from .auto_update import AutoUpdateScheduler
lazy from .config.persistence import SaveResult
lazy from .configuration_actions import ConfigurationActions, Confirmation
lazy from .logging import LogBridge
lazy from .main_window import MainWindow
lazy from .release_notes import extract_release_summary
lazy from .runtime import TaskRuntime
lazy from .state import CachedReleaseNotes, GUIState
lazy from .tray_icon import AppTrayIcon
lazy from .update_controller import GuiUpdateController, UpdateState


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
        fetch_installed_notes_on_startup: bool = False,
    ) -> None:
        self.runtime = runtime
        self.updater = updater
        self._scheduler = scheduler
        self._on_exit = on_exit
        self._tray_available = tray_available
        self._fetch_installed_notes_on_startup = fetch_installed_notes_on_startup
        self._tray_hint_shown = False
        self._notified_update_version: str | None = None
        self._update_info_bar: InfoBar | None = None
        self._update_info_bar_button: PushButton | None = None
        self._pending_window_notifications: list[Callable[[], None]] = []
        self.window = MainWindow(
            icon,
            latest_log_sequence=bridge.latest_sequence,
            on_start=lambda: self.actions.start(),
            on_stop=self.stop_runtime,
            on_save=lambda: self.actions.save(),
            on_update=self.handle_update_action,
            on_exit=lambda: self.actions.exit("window"),
            on_show_release_notes=lambda installed: self.show_release_notes(installed=installed),
        )
        self.actions = ConfigurationActions(self.window.config_editor, runtime, updater, self)
        self.window.config_editor.config_saved.connect(self._sync_auto_update_checks)
        self.window.set_close_to_tray(tray_available)
        self.window.hidden_to_tray.connect(self._show_tray_hint)
        self.window.shown.connect(self._flush_pending_notifications)
        bridge.connect_receiver(self.window.append_log)
        runtime.signals.state_changed.connect(self._handle_runtime_state)
        runtime.signals.config_error_occurred.connect(self.handle_config_error)
        runtime.signals.user_failed.connect(self._handle_user_failure)
        updater.state_changed.connect(self._handle_update_state)
        updater.installed_notes_loaded.connect(self._handle_installed_notes_loaded)
        updater.installed_notes_failed.connect(self._handle_installed_notes_failed)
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
        current = get_app_version()
        known_version = bool(current and current != UNKNOWN_VERSION)
        self.window.set_current_release_notes_available(known_version)
        self.window.show_main_window()
        self.updater.emit_current_state()
        self._sync_auto_update_checks()
        if self._consume_first_boot_release_notes():
            QTimer.singleShot(0, lambda: self.show_release_notes(installed=True))
        elif self._fetch_installed_notes_on_startup and known_version:
            gui_state = GUIState.load()
            if gui_state.last_seen_version != current:
                if self._installed_notes_record() is not None:
                    gui_state.last_seen_version = current
                    QTimer.singleShot(0, lambda: self.show_release_notes(installed=True))
                elif self._auto_update_check_enabled():
                    self.updater.fetch_installed_release_notes(current, auto_open=True, notify_errors=False)

    def close(self) -> None:
        self._pending_window_notifications.clear()
        self._close_update_info_bar()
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

    @staticmethod
    def _installed_notes_record() -> CachedReleaseNotes | None:
        current = get_app_version()
        if not current or current == UNKNOWN_VERSION:
            return None
        state = GUIState.load()
        if state.installed_release_notes is not None and state.installed_release_notes.version == current:
            return state.installed_release_notes
        if state.cached_release_notes is not None and state.cached_release_notes.version == current:
            state.installed_release_notes = CachedReleaseNotes(
                version=state.cached_release_notes.version,
                release_notes=state.cached_release_notes.release_notes,
                release_url=state.cached_release_notes.release_url,
            )
            return state.installed_release_notes
        return None

    def _consume_first_boot_release_notes(self) -> bool:
        state = GUIState.load()
        cached = state.cached_release_notes
        if cached is None or not cached.pending_first_boot:
            return False
        cached.pending_first_boot = False
        current = get_app_version()
        if state.dismissed_update_version == current:
            state.dismissed_update_version = None
        if not current or current == UNKNOWN_VERSION or cached.version != current:
            return False
        state.last_seen_version = current
        state.installed_release_notes = CachedReleaseNotes(
            version=cached.version,
            release_notes=cached.release_notes,
            release_url=cached.release_url,
        )
        return True

    def _handle_installed_notes_loaded(
        self, version: str, release_notes: str, release_url: str, auto_open: bool
    ) -> None:
        state = GUIState.load()
        state.installed_release_notes = CachedReleaseNotes(
            version=version,
            release_notes=release_notes,
            release_url=release_url,
        )
        current = get_app_version()
        if version != current:
            return
        state.last_seen_version = current
        if auto_open or self.window.has_open_installed_notes_dialog:
            self.show_release_notes(installed=True)

    def _handle_installed_notes_failed(self, version: str, detail: str, notify_errors: bool) -> None:
        if version == get_app_version() and self.window.has_open_installed_notes_dialog:
            self.window.show_release_notes_dialog(
                version=version,
                release_notes=tr("update.error.content", detail=detail),
                state="current",
                release_url=f"{REPOSITORY_RELEASES_URL}/tag/v{version}",
                installed_mode=True,
            )
        if notify_errors:
            InfoBar.error(
                tr("update.error.title"),
                tr("update.error.content", detail=detail),
                orient=Qt.Orientation.Horizontal,
                position=InfoBarPosition.TOP,
                duration=10000,
                parent=self.window,
            )

    def _flush_pending_notifications(self) -> None:
        if not self.window.isVisible() or not self._pending_window_notifications:
            return
        pending = list(self._pending_window_notifications)
        self._pending_window_notifications.clear()
        for callback in pending:
            callback()

    def _close_update_info_bar(self) -> None:
        self._update_info_bar_button = None
        if self._update_info_bar is not None:
            bar = self._update_info_bar
            self._update_info_bar = None
            bar.close()

    def _show_update_info_bar(self, version: str, title: str, summary: str) -> None:
        if (
            not self.window.isVisible()
            or self.updater.state not in {"available", "downloading", "ready"}
            or self.updater.version != version
            or GUIState.load().dismissed_update_version == version
        ):
            return

        self._close_update_info_bar()
        bar = InfoBar.info(
            title,
            summary,
            orient=Qt.Orientation.Vertical,
            position=InfoBarPosition.TOP_RIGHT,
            duration=15000,
            parent=self.window,
        )
        view_button = PushButton(FluentIcon.DOCUMENT, tr("update.release_notes.view"), bar)
        view_button.clicked.connect(lambda: self.show_release_notes(installed=False))
        bar.addWidget(view_button)
        self._update_info_bar = bar
        self._update_info_bar_button = view_button

        def clear_ref() -> None:
            if self._update_info_bar is bar:
                self._update_info_bar = None
                self._update_info_bar_button = None

        bar.closedSignal.connect(clear_ref)

    def _handle_update_state(
        self,
        state: UpdateState,
        version: str = "",
        release_notes: str = "",
        latest_version: str = "",
    ) -> None:
        self.window.set_update_state(state, version, release_notes, latest_version)
        gui_state = GUIState.load()

        if version and state in {"available", "downloading", "ready", "applying"}:
            existing = gui_state.cached_release_notes
            keep_first_boot = existing.pending_first_boot if (existing and existing.version == version) else False
            gui_state.cached_release_notes = CachedReleaseNotes(
                version=version,
                release_notes=release_notes,
                release_url=self.updater.release_url,
                latest_version=latest_version,
                pending_first_boot=keep_first_boot,
            )
        elif state not in {"available", "downloading", "ready"}:
            self._close_update_info_bar()

        if state != "available" or not version:
            return
        if self._notified_update_version == version or gui_state.dismissed_update_version == version:
            return

        self._notified_update_version = version
        intermediate = bool(latest_version and latest_version != version)
        title_key = "update.notification.intermediate_title" if intermediate else "update.notification.available_title"
        title = tr(title_key, version=version, latest=latest_version)
        summary = extract_release_summary(release_notes) or tr("update.notification.available_body")

        if self.window.isVisible():
            self._show_update_info_bar(version, title, summary)
        else:
            self._show_tray_message(f"{title}\n{summary}", QSystemTrayIcon.MessageIcon.Information, 10000)
            self._pending_window_notifications.append(
                lambda v=version, t=title, s=summary: self._show_update_info_bar(v, t, s)
            )

    def _show_installed_release_notes(self) -> None:
        current = get_app_version()
        if not current or current == UNKNOWN_VERSION:
            return
        record = self._installed_notes_record()
        if not self.window.isVisible():
            self.window.show_main_window()
        if record is not None:
            GUIState.load().last_seen_version = current
            self.window.show_release_notes_dialog(
                version=record.version,
                release_notes=record.release_notes,
                state="current",
                release_url=record.release_url,
                installed_mode=True,
            )
            return
        self.window.show_release_notes_dialog(
            version=current,
            release_notes=tr("update.release_notes.loading", version=current),
            state="current",
            release_url=f"{REPOSITORY_RELEASES_URL}/tag/v{current}",
            installed_mode=True,
        )
        self.updater.fetch_installed_release_notes(current, auto_open=False, notify_errors=True)

    def _show_available_release_notes(self) -> None:
        cached = GUIState.load().cached_release_notes
        has_live = bool(self.updater.version)
        version = self.updater.version if has_live else (cached.version if cached is not None else "")
        if not version:
            return
        notes = self.updater.release_notes if has_live else (cached.release_notes if cached is not None else "")
        latest = self.updater.latest_version if has_live else (cached.latest_version if cached is not None else "")
        url = self.updater.release_url if has_live else (cached.release_url if cached is not None else "")
        if not self.window.isVisible():
            self.window.show_main_window()
        self.window.show_release_notes_dialog(
            version=version,
            release_notes=notes,
            state=self.updater.state,
            latest_version=latest,
            release_url=url,
            installed_mode=False,
        )

    def show_release_notes(self, *, installed: bool = False) -> None:
        self._close_update_info_bar()
        if installed:
            self._show_installed_release_notes()
        else:
            self._show_available_release_notes()

    def _handle_update_error(self, detail: str) -> None:
        self.actions.update_failed()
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
            "GUI received runtime configuration error; section={}, runtime_running={}, window_visible={}; "
            "opening configuration editor",
            exc.section,
            self.runtime.is_running,
            self.window.isVisible(),
        )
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
        if source == "update_restart":
            gui_state = GUIState.load()
            version = self.updater.version
            if version:
                gui_state.cached_release_notes = CachedReleaseNotes(
                    version=version,
                    release_notes=self.updater.release_notes,
                    release_url=self.updater.release_url,
                    latest_version=self.updater.latest_version,
                    pending_first_boot=True,
                )
            elif gui_state.cached_release_notes is not None:
                gui_state.cached_release_notes.pending_first_boot = True
        self.window.allow_exit()
        self._on_exit(source)

    def save_gui_state(self) -> None:
        self.window.update_state()
        GUIState.save()
