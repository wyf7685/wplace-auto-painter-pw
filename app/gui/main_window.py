from typing import override
lazy from collections.abc import Callable

from PySide6.QtCore import Signal, Slot
lazy from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
lazy from PySide6.QtGui import QCloseEvent, QIcon
lazy from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
lazy from qfluentwidgets import DotInfoBadge, FluentIcon, InfoBar, InfoBarPosition, NavigationItemPosition

lazy from app.const import APP_NAME
lazy from app.i18n import tr

from ._window import FluentWindow
lazy from .about_page import AboutPage
lazy from .config import ConfigEditorWidget
lazy from .logging import AnsiLogViewer, LogEntry
lazy from .release_notes_dialog import ReleaseNotesDialog
lazy from .runtime import runtime_active
lazy from .state import GUIState
lazy from .tool_row import ToolRowWidget
lazy from .update_controller import UpdateSnapshot, UpdateState


class MainWindow(FluentWindow):
    hidden_to_tray = Signal()
    shown = Signal()
    obscured = Signal()
    dismissal_changed = Signal(str, bool)

    def __init__(
        self,
        icon: QIcon,
        *,
        latest_log_sequence: Callable[[], int],
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        on_save: Callable[[], None],
        on_update: Callable[[], None],
        on_exit: Callable[[], None],
        on_show_release_notes: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__()
        self._allow_close = False
        self._window_properties_loaded = False
        self._close_to_tray = True

        self._on_start = on_start
        self._on_stop = on_stop
        self._on_save = on_save
        self._on_update = on_update
        self._on_exit = on_exit
        self._on_show_release_notes = on_show_release_notes

        self._tool_rows: list[ToolRowWidget] = []
        self._about_content: AboutPage | None = None
        self._release_notes_dialog: ReleaseNotesDialog | None = None
        self._has_current_release_notes = False
        self._update_state = UpdateSnapshot("idle")
        self._update_progress: tuple[int, int] | None = None
        self._dismissed_version: str | None = None
        self._notified_version = ""

        self.setWindowTitle(tr("main.window_title", app_name=APP_NAME))
        self.setWindowIcon(icon)
        self.resize(1160, 760)
        self.navigationInterface.setExpandWidth(120)

        self.config_editor = ConfigEditorWidget()
        self.log_viewer = AnsiLogViewer(latest_sequence=latest_log_sequence)

        self.config_page = self._build_page(self.config_editor, "ConfigPage")
        self.logs_page = self._build_page(self.log_viewer, "LogsPage")
        self.about_page = QWidget(self)
        self.about_page.setObjectName("AboutPage")

        self.addSubInterface(self.config_page, FluentIcon.SETTING, tr("main.nav.config"))
        self.addSubInterface(self.logs_page, FluentIcon.DOCUMENT, tr("main.nav.logs"))
        about_item = self.addSubInterface(
            self.about_page,
            FluentIcon.INFO,
            tr("main.nav.about"),
            position=NavigationItemPosition.BOTTOM,
        )
        self._update_badge: DotInfoBadge = DotInfoBadge.error(parent=about_item.itemWidget)
        self._update_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        # The icon stays at the left edge even when navigation expands.
        self._update_badge.setFixedSize(7, 7)
        self._update_badge.move(26, 3)
        self._update_badge.hide()
        self.switchTo(self.config_page)

    def _build_page(self, content: QWidget, name: str) -> QWidget:
        page = QWidget(self)
        page.setObjectName(name)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 12, 16, 16)
        layout.setSpacing(10)
        layout.addWidget(self._create_tool_row())
        layout.addWidget(content)
        return page

    def _create_tool_row(self) -> ToolRowWidget:
        tool_row = ToolRowWidget(
            self,
            on_start=self._on_start,
            on_stop=self._on_stop,
            on_save=self._on_save,
            on_exit=self._on_exit,
        )
        self._tool_rows.append(tool_row)
        return tool_row

    @override
    def switchTo(self, interface: QWidget) -> None:
        if interface is self.about_page and self._about_content is None:
            content = AboutPage(
                self.windowIcon(),
                self._on_update,
                self.about_page,
                on_show_release_notes=self._on_show_release_notes,
            )
            layout = QVBoxLayout(self.about_page)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.addWidget(content)
            self._about_content = content
            content.set_current_release_notes_available(self._has_current_release_notes)
            content.set_update_state(self._update_state)
            if self._update_progress is not None:
                content.set_update_progress(*self._update_progress)
        super().switchTo(interface)
        if interface is self.about_page:
            self._update_badge.hide()

    def set_runtime_state(self, state: str) -> None:
        self.config_editor.set_runtime_active(runtime_active(state))
        for tool_row in self._tool_rows:
            tool_row.state_changed.emit(state)

    @Slot(object)
    def append_log(self, entry: LogEntry) -> None:
        self.log_viewer.append_entry(entry)

    def goto_config_page(self) -> None:
        self.switchTo(self.config_page)

    def goto_logs_page(self) -> None:
        self.switchTo(self.logs_page)

    def _sync_update_badge(self) -> None:
        state, version = self._update_state.state, self._update_state.version
        dismissed = bool(version) and self._dismissed_version == version
        visible = (
            state in {"available", "downloading", "ready"}
            and not dismissed
            and self.stackedWidget.currentWidget() is not self.about_page
        )
        self._update_badge.setVisible(visible)

    @property
    def has_update_badge(self) -> bool:
        return not self._update_badge.isHidden()

    @property
    def has_open_installed_notes_dialog(self) -> bool:
        dialog = self._release_notes_dialog
        return bool(dialog is not None and not dialog.is_closing and dialog.isVisible() and dialog.is_installed_mode)

    def set_current_release_notes_available(self, available: bool) -> None:
        self._has_current_release_notes = available
        if self._about_content is not None:
            self._about_content.set_current_release_notes_available(available)

    def show_release_notes_dialog(
        self,
        *,
        version: str,
        release_notes: str,
        state: UpdateState = "current",
        latest_version: str = "",
        release_url: str = "",
        installed_mode: bool = False,
    ) -> ReleaseNotesDialog:
        dialog = self._release_notes_dialog
        update_callback = None if installed_mode else self._on_update
        if dialog is not None and not dialog.is_closing and dialog.isVisible():
            dialog.set_content(
                state=state,
                version=version,
                release_notes=release_notes,
                latest_version=latest_version,
                release_url=release_url,
                installed_mode=installed_mode,
                on_update=update_callback,
            )
            if not installed_mode and state == "downloading" and self._update_progress is not None:
                dialog.set_update_progress(*self._update_progress)
            dialog.raise_()
            dialog.activateWindow()
            return dialog

        dialog = ReleaseNotesDialog(
            self,
            version=version,
            release_notes=release_notes,
            state=state,
            latest_version=latest_version,
            release_url=release_url,
            installed_mode=installed_mode,
            on_update=update_callback,
        )
        if not installed_mode and state == "downloading" and self._update_progress is not None:
            dialog.set_update_progress(*self._update_progress)
        dialog.set_dismissed_version(self._dismissed_version)
        dialog.dismissal_changed.connect(self.dismissal_changed.emit)
        self._release_notes_dialog = dialog

        def cleanup(_result: int) -> None:
            if self._release_notes_dialog is dialog:
                self._release_notes_dialog = None
                self.shown.emit()
            dialog.deleteLater()

        dialog.finished.connect(cleanup)
        dialog.open()
        return dialog

    def _maybe_show_fallback_update_bar(self, version: str, latest_version: str) -> None:
        target = latest_version or version
        dismissed = bool(version) and self._dismissed_version == version
        if target == self._notified_version or dismissed:
            return
        self._notified_version = target
        if self._on_show_release_notes is None and self.isVisible() and not self.isMinimized():
            InfoBar.info(
                tr("update.title"),
                tr("update.state.available", version=target),
                position=InfoBarPosition.TOP,
                duration=3000,
                parent=self,
            )

    def set_dismissed_version(self, version: str | None) -> None:
        self._dismissed_version = version
        if self._release_notes_dialog is not None:
            self._release_notes_dialog.set_dismissed_version(version)
        self._sync_update_badge()

    def set_update_state(self, snapshot: UpdateSnapshot) -> None:
        state = snapshot.state
        # Prevent new drafts after the user has approved saving or discarding changes.
        if state == "applying" or self._update_state.state == "applying":
            self.config_page.setEnabled(state != "applying")
        self._update_state = snapshot
        self._update_progress = None
        if self._about_content is not None:
            self._about_content.set_update_state(snapshot)
        if self._release_notes_dialog is not None:
            self._release_notes_dialog.set_update_state(snapshot)

        if state == "available":
            self._maybe_show_fallback_update_bar(snapshot.version, snapshot.latest_version)
            self._sync_update_badge()
        elif state in {"downloading", "ready"}:
            self._sync_update_badge()
        elif state != "checking":
            self._update_badge.hide()

    @Slot(int, int)
    def set_update_progress(self, downloaded: int, total: int) -> None:
        if self._update_state.state != "downloading":
            return
        self._update_progress = (downloaded, total)
        if self._about_content is not None:
            self._about_content.set_update_progress(downloaded, total)
        if self._release_notes_dialog is not None:
            self._release_notes_dialog.set_update_progress(downloaded, total)

    def _move_to_screen_center(self) -> None:
        geometry = self.screen().availableGeometry()
        frame = self.frameGeometry()
        frame.moveCenter(geometry.center())
        self.move(frame.topLeft())

    @staticmethod
    def _point_on_visible_screen(point: QPoint) -> bool:
        return any(screen.availableGeometry().contains(point) for screen in QApplication.screens())

    def _load_window_properties(self) -> None:
        state = GUIState.load().main_window

        if (window_size := state.size_value) is not None and window_size.width() > 200 and window_size.height() > 120:
            self.resize(window_size)

        if (point := state.top_left_point) is not None and self._point_on_visible_screen(point):
            self.move(point)
        else:
            self._move_to_screen_center()

    @property
    def can_show_notification(self) -> bool:
        return (
            self.isVisible()
            and not self.isMinimized()
            and self._release_notes_dialog is None
            and QApplication.activeModalWidget() is None
        )

    @override
    def event(self, event: QEvent) -> bool:
        kind = event.type()
        handled = super().event(event)
        minimized = kind == QEvent.Type.WindowStateChange and self.isMinimized()
        if kind in (QEvent.Type.WindowBlocked, QEvent.Type.Hide) or minimized:
            self.obscured.emit()
        elif kind in (QEvent.Type.WindowStateChange, QEvent.Type.WindowUnblocked, QEvent.Type.Show):
            # Qt may still be removing the modal widget from its stack.
            QTimer.singleShot(0, self, self.shown.emit)
        return handled

    def show_main_window(self) -> None:
        if not self._window_properties_loaded:
            self._load_window_properties()
            self._window_properties_loaded = True
        self.show()
        self.raise_()
        self.activateWindow()

    def set_close_to_tray(self, enabled: bool) -> None:
        self._close_to_tray = enabled

    def allow_exit(self) -> None:
        self._allow_close = True

    def update_state(self) -> None:
        state = GUIState.load().main_window
        state.top_left_point = self.pos()
        state.size_value = self.size()

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if self._allow_close:
            super().closeEvent(event)
            return

        event.ignore()
        if self._close_to_tray:
            self.hide()
            self.hidden_to_tray.emit()
        else:
            self._on_exit()
