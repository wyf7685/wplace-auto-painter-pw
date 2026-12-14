lazy from collections.abc import Callable

lazy from PySide6.QtCore import Qt, QTimer, QUrl
lazy from PySide6.QtGui import QDesktopServices
lazy from PySide6.QtWidgets import QSystemTrayIcon
lazy from qfluentwidgets import FluentIcon, InfoBar, InfoBarPosition, PushButton

lazy from app.const import REPOSITORY_RELEASES_URL
lazy from app.i18n import tr
lazy from app.version import UNKNOWN_VERSION, get_app_version

lazy from ..configuration_actions import ConfigurationActions
lazy from ..main_window import MainWindow
lazy from ..release_notes.parsing import extract_release_summary
lazy from ..state import CachedReleaseNotes, GUIState
lazy from .controller import GuiUpdateController
lazy from .model import UpdateSnapshot
lazy from .presentation import is_intermediate


class UpdateCoordinator:
    def __init__(
        self,
        window: MainWindow,
        updater: GuiUpdateController,
        actions: ConfigurationActions,
        show_tray_message: Callable[[str, QSystemTrayIcon.MessageIcon, int], bool],
    ) -> None:
        self.window = window
        self.updater = updater
        self._snapshot = updater.snapshot
        self.actions = actions
        self._show_tray_message = show_tray_message
        self._notified_update_version: str | None = None
        self._update_info_bar: InfoBar | None = None
        self._update_info_bar_button: PushButton | None = None
        self._startup_notes_pending = False
        self._pending_update_version: str | None = None
        self.window.dismissal_changed.connect(self._set_dismissed)
        self.window.set_dismissed_version(GUIState.load().dismissed_update_version)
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
        if self._consume_first_boot_release_notes():
            self._schedule_startup_notes()
        elif fetch_installed_notes and known_version:
            gui_state = GUIState.load()
            if gui_state.last_seen_version != current:
                if self._installed_notes_record() is not None:
                    self._schedule_startup_notes()
                elif auto_check:
                    self._startup_notes_pending = True
                    self.updater.fetch_installed_release_notes(current)

    def _schedule_startup_notes(self) -> None:
        self._startup_notes_pending = True
        QTimer.singleShot(0, self.window, self._open_startup_notes)

    def _open_startup_notes(self) -> None:
        if not self._startup_notes_pending:
            return
        self._startup_notes_pending = False
        if self.window.can_show_notification and self.updater.state not in {"downloading", "applying"}:
            self.show_release_notes(installed=True)

    def close(self) -> None:
        self._startup_notes_pending = False
        self._pending_update_version = None
        self._close_update_info_bar()

    def prepare_restart(self) -> None:
        gui_state = GUIState.load()
        if self._snapshot.version:
            gui_state.cached_release_notes = self._cache_record(self._snapshot, pending_first_boot=True)
        elif gui_state.cached_release_notes is not None:
            gui_state.cached_release_notes.pending_first_boot = True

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
            self.window.set_dismissed_version(None)
        if not current or current == UNKNOWN_VERSION or cached.version != current:
            return False
        state.last_seen_version = current
        state.installed_release_notes = CachedReleaseNotes(
            version=cached.version,
            release_notes=cached.release_notes,
            release_url=cached.release_url,
        )
        return True

    def _handle_installed_notes_loaded(self, version: str, release_notes: str, release_url: str) -> None:
        state = GUIState.load()
        state.installed_release_notes = CachedReleaseNotes(
            version=version,
            release_notes=release_notes,
            release_url=release_url,
        )
        current = get_app_version()
        if version != current:
            return
        if self.window.has_open_installed_notes_dialog:
            self._show_installed_release_notes()
        else:
            self._open_startup_notes()

    def _handle_installed_notes_failed(self, version: str, detail: str) -> None:
        self._startup_notes_pending = False
        if version == get_app_version() and self.window.has_open_installed_notes_dialog:
            self.window.show_release_notes_dialog(
                version=version,
                release_notes=tr("update.error.content", detail=detail),
                state="current",
                release_url=f"{REPOSITORY_RELEASES_URL}/tag/v{version}",
                installed_mode=True,
            )

    def _defer_notifications(self) -> None:
        self._startup_notes_pending = False
        if self._update_info_bar is not None:
            self._pending_update_version = self._notified_update_version
            self._close_update_info_bar()

    def _flush_pending_notifications(self) -> None:
        version = self._pending_update_version
        if not version or not self.window.can_show_notification:
            return
        self._pending_update_version = None
        if (
            self._snapshot.state != "available"
            or self._snapshot.version != version
            or GUIState.load().dismissed_update_version == version
        ):
            return
        self._notified_update_version = version
        self._show_update_info_bar(*self._update_message(self._snapshot))

    def _close_update_info_bar(self) -> None:
        self._update_info_bar_button = None
        if self._update_info_bar is not None:
            bar = self._update_info_bar
            self._update_info_bar = None
            bar.close()

    @staticmethod
    def _update_message(snapshot: UpdateSnapshot) -> tuple[str, str]:
        version, latest = snapshot.version, snapshot.latest_version
        intermediate = is_intermediate(version, latest)
        title_key = "update.notification.intermediate_title" if intermediate else "update.notification.available_title"
        title = tr(title_key, version=version, latest=latest)
        summary = extract_release_summary(snapshot.release_notes) or tr("update.notification.available_body")
        return title, summary

    def _show_update_info_bar(self, title: str, summary: str) -> None:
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

    @staticmethod
    def _cache_record(snapshot: UpdateSnapshot, *, pending_first_boot: bool) -> CachedReleaseNotes:
        return CachedReleaseNotes(
            version=snapshot.version,
            release_notes=snapshot.release_notes,
            release_url=snapshot.release_url,
            latest_version=snapshot.latest_version,
            pending_first_boot=pending_first_boot,
        )

    def _set_dismissed(self, version: str, checked: bool) -> None:
        state = GUIState.load()
        if checked:
            state.dismissed_update_version = version
        elif state.dismissed_update_version == version:
            state.dismissed_update_version = None
        self.window.set_dismissed_version(state.dismissed_update_version)

    def _handle_update_state(self, snapshot: UpdateSnapshot) -> None:
        self._snapshot = snapshot
        state, version = snapshot.state, snapshot.version
        self.window.set_update_state(snapshot)
        gui_state = GUIState.load()

        if version and state in {"available", "downloading", "ready", "applying"}:
            existing = gui_state.cached_release_notes
            keep_first_boot = existing.pending_first_boot if (existing and existing.version == version) else False
            gui_state.cached_release_notes = self._cache_record(snapshot, pending_first_boot=keep_first_boot)
        elif state not in {"available", "downloading", "ready"}:
            self._close_update_info_bar()

        if state != "available" or not version:
            self._pending_update_version = None
            if state in {"downloading", "applying"}:
                self._startup_notes_pending = False
                self._close_update_info_bar()
            return
        if version in {self._notified_update_version, self._pending_update_version, gui_state.dismissed_update_version}:
            return

        self._pending_update_version = version
        if not self.window.isVisible():
            title, summary = self._update_message(snapshot)
            self._show_tray_message(f"{title}\n{summary}", QSystemTrayIcon.MessageIcon.Information, 10000)
        self._flush_pending_notifications()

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
        self.updater.fetch_installed_release_notes(current)

    def _show_available_release_notes(self) -> None:
        snapshot = self._snapshot
        record = snapshot if snapshot.version else GUIState.load().cached_release_notes
        if record is None or not record.version:
            return
        self._pending_update_version = None
        self._notified_update_version = record.version
        self._close_update_info_bar()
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
            self._defer_notifications()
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
