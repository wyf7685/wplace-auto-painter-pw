from collections.abc import Callable
from typing import Protocol

lazy from PySide6.QtCore import QTimer, SignalInstance
lazy from PySide6.QtWidgets import QSystemTrayIcon

lazy from app.const import REPOSITORY_RELEASES_URL
lazy from app.version import UNKNOWN_VERSION, get_app_version

from .notifications import NotificationView, UpdateNotifications
lazy from ..configuration_actions import ConfigurationActions
lazy from ..release_notes.browser import open_safe_https_url
lazy from ..signals import BoundSignal
lazy from ..state import GUIState
lazy from .cache import ReleaseNotesCache
lazy from .controller import GuiUpdateController
lazy from .model import DownloadProgress, UpdateErrorDetail, UpdateSnapshot, UpdateState


class NotesStatus(Protocol):
    def set_installed_status(self, error: UpdateErrorDetail | None = None) -> None: ...


class UpdateView(NotificationView, Protocol):
    @property
    def shown(self) -> SignalInstance: ...
    @property
    def obscured(self) -> SignalInstance: ...
    @property
    def dismissal_changed(self) -> BoundSignal[str, bool]: ...
    @property
    def reading_update_changed(self) -> BoundSignal[bool]: ...
    @property
    def has_open_installed_notes_dialog(self) -> bool: ...
    def show_main_window(self) -> None: ...
    def set_dismissed_version(self, version: str | None) -> None: ...
    def set_current_release_notes_available(self, available: bool) -> None: ...
    def set_update_state(self, snapshot: UpdateSnapshot) -> None: ...
    def set_update_progress(self, progress: DownloadProgress) -> None: ...
    def show_release_notes_dialog(self, snapshot: UpdateSnapshot, *, installed_mode: bool = False) -> NotesStatus: ...


class UpdateCoordinator:
    def __init__(
        self,
        window: UpdateView,
        updater: GuiUpdateController,
        actions: ConfigurationActions,
        show_tray_message: Callable[[str, QSystemTrayIcon.MessageIcon, int], bool],
        gui_state: GUIState,
        *,
        on_persist_state: Callable[[], None] | None = None,
    ) -> None:
        self._view = window
        self.updater = updater
        self._snapshot = updater.snapshot
        self.actions = actions
        self.notifications = UpdateNotifications(
            window,
            show_tray_message,
            show_notes=self.show_release_notes,
            on_banner_closed=self._open_startup_notes,
        )
        self._waiting_for_banner = False
        self._startup_notes_pending = False
        self._first_boot_pending = False
        self._cache = ReleaseNotesCache(gui_state, on_persist=on_persist_state)
        self._view.dismissal_changed.connect(self._set_dismissed)
        self._view.reading_update_changed.connect(updater.set_reading_update)
        self._view.set_dismissed_version(self._cache.dismissed_version)
        self._view.shown.connect(self._flush_pending_notifications)
        self._view.obscured.connect(self._defer_notifications)
        updater.state_changed.connect(self._handle_update_state)
        updater.installed_notes_loaded.connect(self._handle_installed_notes_loaded)
        updater.installed_notes_failed.connect(self._handle_installed_notes_failed)
        updater.progress_changed.connect(self._view.set_update_progress)
        updater.error_occurred.connect(self._handle_update_error)
        updater.restart_requested.connect(self.actions.restart_for_update)

    def start(self, *, fetch_installed_notes: bool, auto_check: bool) -> None:
        current = get_app_version()
        known_version = bool(current and current != UNKNOWN_VERSION)
        self._view.set_current_release_notes_available(known_version)
        self.updater.emit_current_state()
        dismissed = self._cache.dismissed_version
        first_boot = self._cache.prepare_first_boot(current)
        if dismissed != self._cache.dismissed_version:
            self._view.set_dismissed_version(self._cache.dismissed_version)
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
        QTimer.singleShot(0, self._view.window(), self._open_startup_notes)

    def _open_startup_notes(self) -> None:
        if not self._startup_notes_pending and not self._first_boot_pending:
            return
        if self._waiting_for_banner and self.notifications.has_reminder and not self._first_boot_pending:
            return
        if not self._view.can_show_notification or self.updater.state in (
            UpdateState.DOWNLOADING,
            UpdateState.APPLYING,
        ):
            return
        if self._cache.installed(get_app_version()) is not None:
            self.show_release_notes(installed=True)

    def close(self) -> None:
        self._startup_notes_pending = False
        self._first_boot_pending = False
        self.notifications.close()

    def retranslate(self) -> None:
        self.notifications.retranslate(self._snapshot)

    def prepare_restart(self) -> None:
        self._cache.prepare_restart(self._snapshot)

    def _handle_installed_notes_loaded(self, version: str, release_notes: str, release_url: str) -> None:
        current = get_app_version()
        if version != current:
            return
        record = self._cache.store_installed(version, release_notes, release_url)
        if self._view.has_open_installed_notes_dialog:
            self._display_installed(record.version, record.release_notes, record.release_url)
            self._cache.mark_seen(current)
        else:
            self._open_startup_notes()

    def _handle_installed_notes_failed(self, version: str, detail: UpdateErrorDetail) -> None:
        self._startup_notes_pending = False
        if version == get_app_version() and self._view.has_open_installed_notes_dialog:
            self._display_installed(version, error=detail)

    def _display_installed(
        self, version: str, notes: str | None = None, url: str | None = None, *, error: UpdateErrorDetail | None = None
    ) -> None:
        if url is None:
            url = f"{REPOSITORY_RELEASES_URL}/tag/v{version}"
        dialog = self._view.show_release_notes_dialog(
            UpdateSnapshot(UpdateState.CURRENT, version, notes or "", release_url=url), installed_mode=True
        )
        if notes is None:
            dialog.set_installed_status(error)

    def _defer_notifications(self) -> None:
        self._waiting_for_banner = True
        self.notifications.defer()

    def _flush_pending_notifications(self) -> None:
        if self._first_boot_pending:
            self._open_startup_notes()
        self.notifications.flush(self._snapshot, self._cache.dismissed_version)
        if self._view.can_show_notification and self.notifications.banner is None:
            self._waiting_for_banner = False
        self._open_startup_notes()

    def _set_dismissed(self, version: str, checked: bool) -> None:
        self._cache.set_dismissed(version, checked)
        self._view.set_dismissed_version(self._cache.dismissed_version)

    def _handle_update_state(self, snapshot: UpdateSnapshot) -> None:
        if self._snapshot.state is UpdateState.AVAILABLE and snapshot.state is UpdateState.IDLE:
            self._cache.forget_update()
        self._snapshot = snapshot
        self._view.set_update_state(snapshot)
        self._cache.remember_update(snapshot)
        if snapshot.state in (UpdateState.DOWNLOADING, UpdateState.APPLYING):
            self._startup_notes_pending = False
        elif self._first_boot_pending:
            self._open_startup_notes()
        self.notifications.update(snapshot, self._cache.dismissed_version)

    def _show_installed_release_notes(self) -> None:
        current = get_app_version()
        if not current or current == UNKNOWN_VERSION:
            return
        record = self._cache.installed(current)
        if not self._view.window().isVisible():
            self._view.show_main_window()
        if record is not None:
            self._display_installed(record.version, record.release_notes, record.release_url)
            if self._first_boot_pending:
                self._first_boot_pending = False
                self._cache.complete_first_boot(current)
            else:
                self._cache.mark_seen(current)
            return
        self._display_installed(current)
        self.updater.fetch_installed_release_notes(current)

    def _show_available_release_notes(self) -> None:
        snapshot = self._cache.available(self._snapshot)
        if snapshot is None or not snapshot.version:
            return
        self.notifications.mark_viewed(snapshot.version)
        if not self._view.window().isVisible():
            self._view.show_main_window()
        self._view.show_release_notes_dialog(snapshot)

    def show_release_notes(self, *, installed: bool = False) -> None:
        if self.updater.state is UpdateState.APPLYING:
            return
        if installed:
            self.notifications.defer(requeue_active_banner=True)
            self._show_installed_release_notes()
        else:
            self._show_available_release_notes()
        self._startup_notes_pending = False

    def _handle_update_error(self, detail: UpdateErrorDetail) -> None:
        self.actions.update_failed()
        self.notifications.show_error(detail)

    def handle_update_action(self) -> None:
        match self.updater.state:
            case UpdateState.UNSUPPORTED:
                open_safe_https_url(REPOSITORY_RELEASES_URL)
            case UpdateState.IDLE | UpdateState.CURRENT | UpdateState.ERROR:
                self.updater.check(notify_errors=True)
            case UpdateState.AVAILABLE:
                self.updater.download()
            case UpdateState.READY:
                self.actions.install_update()
