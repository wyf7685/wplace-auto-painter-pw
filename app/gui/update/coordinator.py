lazy from collections.abc import Callable

lazy from PySide6.QtCore import QTimer
lazy from PySide6.QtWidgets import QSystemTrayIcon

lazy from app.const import REPOSITORY_RELEASES_URL
lazy from app.i18n import tr
lazy from app.version import UNKNOWN_VERSION, get_app_version

lazy from ..configuration_actions import ConfigurationActions
lazy from ..main_window import MainWindow
lazy from ..release_notes.browser import open_safe_https_url
lazy from ..state import GUIState
lazy from .cache import ReleaseNotesCache
lazy from .controller import GuiUpdateController
lazy from .model import UpdateSnapshot
lazy from .notifications import UpdateNotifications


class UpdateCoordinator:
    def __init__(
        self,
        window: MainWindow,
        updater: GuiUpdateController,
        actions: ConfigurationActions,
        show_tray_message: Callable[[str, QSystemTrayIcon.MessageIcon, int], bool],
        gui_state: GUIState,
        *,
        on_persist_state: Callable[[], None] | None = None,
    ) -> None:
        self.window = window
        self.updater = updater
        self._snapshot = updater.snapshot
        self.actions = actions
        self.notifications = UpdateNotifications(window, show_tray_message, self.show_release_notes)
        self._startup_notes_pending = False
        self._first_boot_pending = False
        self._cache = ReleaseNotesCache(gui_state, on_persist=on_persist_state)
        self.window.dismissal_changed.connect(self._set_dismissed)
        self.window.set_dismissed_version(self._cache.dismissed_version)
        self.window.shown.connect(self._flush_pending_notifications)
        self.window.obscured.connect(self._defer_notifications)
        updater.state_changed.connect(self._handle_update_state)
        updater.installed_notes_loaded.connect(self._handle_installed_notes_loaded)
        updater.installed_notes_failed.connect(self._handle_installed_notes_failed)
        updater.progress_changed.connect(self.window.set_update_progress)
        updater.error_occurred.connect(self._handle_update_error)
        updater.restart_requested.connect(self.actions.restart_for_update)

    def start(self, *, fetch_installed_notes: bool, auto_check: bool) -> None:
        current = get_app_version()
        known_version = bool(current and current != UNKNOWN_VERSION)
        self.window.set_current_release_notes_available(known_version)
        self.updater.emit_current_state()
        dismissed = self._cache.dismissed_version
        first_boot = self._cache.prepare_first_boot(current)
        if dismissed != self._cache.dismissed_version:
            self.window.set_dismissed_version(self._cache.dismissed_version)
        if first_boot:
            self._first_boot_pending = True
            self._schedule_startup_notes()
        elif fetch_installed_notes and known_version and not self._cache.has_seen(current):
            if self._cache.installed(current) is not None:
                self._schedule_startup_notes()
            elif auto_check:
                self._startup_notes_pending = True
                self.updater.fetch_installed_release_notes(current)

    def _schedule_startup_notes(self) -> None:
        self._startup_notes_pending = True
        QTimer.singleShot(0, self.window, self._open_startup_notes)

    def _open_startup_notes(self) -> None:
        if not self._startup_notes_pending and not self._first_boot_pending:
            return
        if not self.window.can_show_notification or self.updater.state in {"downloading", "applying"}:
            return
        self._startup_notes_pending = False
        if self._first_boot_pending:
            self._first_boot_pending = False
            self._cache.complete_first_boot(get_app_version())
        self.show_release_notes(installed=True)

    def close(self) -> None:
        self._startup_notes_pending = False
        self._first_boot_pending = False
        self.notifications.close()

    def prepare_restart(self) -> None:
        self._cache.prepare_restart(self._snapshot)

    def _handle_installed_notes_loaded(self, version: str, release_notes: str, release_url: str) -> None:
        record = self._cache.store_installed(version, release_notes, release_url)
        current = get_app_version()
        if version != current:
            return
        if self.window.has_open_installed_notes_dialog:
            self._cache.mark_seen(current)
            self.window.show_release_notes_dialog(
                version=record.version,
                release_notes=record.release_notes,
                state="current",
                release_url=record.release_url,
                installed_mode=True,
            )
        else:
            self._open_startup_notes()

    def _handle_installed_notes_failed(self, version: str, detail: str) -> None:
        self._startup_notes_pending = False
        if version == get_app_version() and self.window.has_open_installed_notes_dialog:
            safe_detail = tr("update.error.content", detail=detail).replace("@", "@\u200b").replace("#", "#\u200b")
            self.window.show_release_notes_dialog(
                version=version,
                release_notes=safe_detail,
                state="current",
                release_url=f"{REPOSITORY_RELEASES_URL}/tag/v{version}",
                installed_mode=True,
            )

    def _defer_notifications(self) -> None:
        self._startup_notes_pending = False
        self.notifications.defer()

    def _flush_pending_notifications(self) -> None:
        if self._first_boot_pending:
            self._open_startup_notes()
        self.notifications.flush(self._snapshot, self._cache.dismissed_version)

    def _set_dismissed(self, version: str, checked: bool) -> None:
        self._cache.set_dismissed(version, checked)
        self.window.set_dismissed_version(self._cache.dismissed_version)

    def _handle_update_state(self, snapshot: UpdateSnapshot) -> None:
        self._snapshot = snapshot
        self.window.set_update_state(snapshot)
        self._cache.remember_update(snapshot)
        if snapshot.state in {"downloading", "applying"}:
            self._startup_notes_pending = False
        current_dialog = self.window.release_notes.current
        if (
            snapshot.state == "available"
            and snapshot.version
            and current_dialog is not None
            and not current_dialog.is_closing
            and not current_dialog.is_installed_mode
        ):
            self.notifications.mark_viewed(snapshot.version)
            return
        self.notifications.update(snapshot, self._cache.dismissed_version)

    def _show_installed_release_notes(self) -> None:
        current = get_app_version()
        if not current or current == UNKNOWN_VERSION:
            return
        record = self._cache.installed(current)
        if not self.window.isVisible():
            self.window.show_main_window()
        if record is not None:
            if self._first_boot_pending:
                self._first_boot_pending = False
                self._cache.complete_first_boot(current)
            else:
                self._cache.mark_seen(current)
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
        self.updater.fetch_installed_release_notes(current)

    def _show_available_release_notes(self) -> None:
        snapshot = self._snapshot
        record = self._cache.available(snapshot)
        if record is None or not record.version:
            return
        self.notifications.mark_viewed(record.version)
        if not self.window.isVisible():
            self.window.show_main_window()
        self.window.show_release_notes_dialog(
            version=record.version,
            release_notes=record.release_notes,
            state=snapshot.state,
            latest_version=record.latest_version,
            release_url=record.release_url,
            installed_mode=False,
        )

    def show_release_notes(self, *, installed: bool = False) -> None:
        self._startup_notes_pending = False
        if installed:
            self.notifications.defer(requeue_active_banner=True)
            self._show_installed_release_notes()
        else:
            self._show_available_release_notes()

    def _handle_update_error(self, detail: str) -> None:
        self.actions.update_failed()
        self.notifications.show_error(detail)

    def handle_update_action(self) -> None:
        match self.updater.state:
            case "unsupported":
                open_safe_https_url(REPOSITORY_RELEASES_URL)
            case "idle" | "current" | "error":
                self.updater.check(notify_errors=True)
            case "available":
                self.updater.download()
            case "ready":
                self.actions.install_update()
