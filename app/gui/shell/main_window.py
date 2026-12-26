from collections.abc import Callable
from datetime import UTC, datetime
from typing import LiteralString, override

from PySide6.QtCore import Signal, Slot
lazy from PySide6.QtCore import QAbstractAnimation, QEvent, QPoint, Qt, QTimer
lazy from PySide6.QtGui import QCloseEvent, QIcon
lazy from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
lazy from qfluentwidgets import (
    DotInfoBadge,
    FluentIcon,
    NavigationDisplayMode,
    NavigationItemPosition,
)
lazy from qfluentwidgets.components.navigation.navigation_widget import NavigationTreeWidget

lazy from app.const import APP_NAME
lazy from app.i18n import tr
lazy from app.wplace.album import is_album_active
lazy from app.wplace.album.model import END, START

from ..widgets import FluentWindow
lazy from ..album import AlbumPage
lazy from ..config import ConfigEditorWidget
lazy from ..logging import AnsiLogViewer, LogEntry
lazy from ..release_notes import ReleaseNotesDialog, ReleaseNotesHost
lazy from ..runtime import RUN_MODES, RunMode, RuntimeState, runtime_active
lazy from ..state import MainWindowState
lazy from ..update import DownloadProgress, UpdateSnapshot
lazy from ..widgets import retranslate_all
lazy from .about_page import AboutPage
lazy from .tool_row import ToolRowWidget


class MainWindow(FluentWindow):
    hidden_to_tray = Signal()
    shown = Signal()
    obscured = Signal()
    dismissal_changed = Signal(str, bool)
    mode_changed = Signal(str)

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
        window_state: MainWindowState | None = None,
    ) -> None:
        super().__init__()
        self._window_state = window_state if window_state is not None else MainWindowState()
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
        self.run_mode: RunMode = "paint"
        self._running = False
        self._config_busy = False
        self._about_content: AboutPage | None = None
        self.release_notes = ReleaseNotesHost(self, on_update, self.dismissal_changed.emit, self.shown.emit)
        self._has_current_release_notes = False
        self._update_state = UpdateSnapshot("idle")
        self._update_progress: DownloadProgress | None = None
        self._dismissed_version: str | None = None

        self.setWindowIcon(icon)
        self.resize(1160, 760)
        self.navigationInterface.setReturnButtonVisible(False)

        self.config_editor = ConfigEditorWidget()
        self.log_viewer = AnsiLogViewer(latest_sequence=latest_log_sequence)

        self.config_page = self._build_page(self.config_editor, "ConfigPage")
        self.album_editor: AlbumPage | None = None
        self.album_page: QWidget | None = None
        if datetime.now(UTC) < END:
            self.album_editor = AlbumPage()
            self.album_page = self._build_page(self.album_editor, "AlbumPage")
        self.logs_page = self._build_page(self.log_viewer, "LogsPage")
        self.about_page = QWidget(self)
        self.about_page.setObjectName("AboutPage")

        # Only non-empty initial text installs NavigationToolTipFilter; setToolTip() alone cannot add it later.
        self._navigation_items: dict[LiteralString, NavigationTreeWidget] = {
            key: self.addSubInterface(page, icon, " ", position=position)
            for key, page, icon, position in (
                ("main.nav.config", self.config_page, FluentIcon.SETTING, NavigationItemPosition.TOP),
                ("main.nav.album", self.album_page, FluentIcon.ALBUM, NavigationItemPosition.TOP),
                ("main.nav.logs", self.logs_page, FluentIcon.DOCUMENT, NavigationItemPosition.TOP),
                ("main.nav.about", self.about_page, FluentIcon.INFO, NavigationItemPosition.BOTTOM),
            )
            if page is not None
        }
        self._translate_navigation()

        self._update_badge: DotInfoBadge = DotInfoBadge.error(
            parent=self._navigation_items["main.nav.about"].itemWidget
        )
        self._update_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        # The icon stays at the left edge even when navigation expands.
        self._update_badge.setFixedSize(7, 7)
        self._update_badge.move(26, 3)
        self._update_badge.hide()
        self.switchTo(self.config_page)
        if self.album_editor is not None:
            self._event_timer = QTimer(self)
            self._event_timer.setSingleShot(True)
            self._event_timer.timeout.connect(self._schedule_event_refresh)
            self._schedule_event_refresh()

    def _schedule_event_refresh(self) -> None:
        self._refresh_modes()
        now = datetime.now(UTC)
        if now < END:
            boundary = START if now < START else END
            self._event_timer.start(min(60_000, int((boundary - now).total_seconds() * 1000) + 1))

    def _adjust_nav_expand_width(self) -> None:
        max_width = max(
            item.itemWidget.fontMetrics().horizontalAdvance(item.text()) for item in self._navigation_items.values()
        )
        width = max_width + 80
        self.navigationInterface.setExpandWidth(width)
        panel = self.navigationInterface.panel
        if panel.displayMode not in (NavigationDisplayMode.EXPAND, NavigationDisplayMode.MENU):
            return

        # setExpandWidth only updates the sizes used on the next expansion.
        for item in self._navigation_items.values():
            item.setFixedWidth(item.EXPAND_WIDTH)
            item.itemWidget.setFixedWidth(item.EXPAND_WIDTH)

        animation = panel.expandAni
        if animation.state() == QAbstractAnimation.State.Running:
            if animation.property("expand"):
                target = animation.endValue()
                target.setWidth(width)
                animation.setEndValue(target)
        else:
            panel.resize(width, panel.height())

    def _translate_navigation(self) -> None:
        self.setWindowTitle(tr("main.window_title", app_name=APP_NAME))
        for key, item in self._navigation_items.items():
            text = tr(key)
            item.setText(text)
            item.setToolTip(text)
        self._adjust_nav_expand_width()

    def retranslate(self) -> None:
        self._translate_navigation()
        retranslate_all(
            *self._tool_rows,
            self.config_editor,
            self.album_editor,
            self.log_viewer,
            self._about_content,
            self.release_notes.current,
        )

    def _build_page(self, content: QWidget, name: str) -> QWidget:
        page = QWidget(self)
        page.setObjectName(name)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 14, 20, 18)
        layout.setSpacing(12)
        layout.addWidget(self._create_tool_row())
        layout.addWidget(content, 1)
        return page

    def _create_tool_row(self) -> ToolRowWidget:
        tool_row = ToolRowWidget(
            self,
            on_start=self._on_start,
            on_stop=self._on_stop,
            on_save=self._on_save,
            on_exit=self._on_exit,
        )

        tool_row.mode_selector.currentIndexChanged.connect(self._choose_mode)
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
                content.set_update_progress(self._update_progress)
        super().switchTo(interface)
        if interface is self.about_page:
            self._update_badge.hide()

    @Slot(int)
    def _choose_mode(self, index: int) -> None:
        if index < 0 or RUN_MODES[index] == self.run_mode:
            return
        if not self._running and not self._config_busy and is_album_active():
            self.set_mode(RUN_MODES[index])
            self.mode_changed.emit(self.run_mode)
        else:
            self.set_mode(self.run_mode)

    def set_mode(self, mode: RunMode) -> None:
        self.run_mode = mode
        for row in self._tool_rows:
            row.mode_selector.setCurrentIndex(RUN_MODES.index(mode))

    def set_config_busy(self, busy: bool) -> None:
        self._config_busy = busy
        self._refresh_modes()

    def _refresh_modes(self) -> None:
        active = self.album_editor is not None and is_album_active()
        if not active and not self._running and self.run_mode != "paint":
            self.set_mode("paint")
        for row in self._tool_rows:
            row.mode_selector.setVisible(active or (self._running and self.run_mode != "paint"))
            row.mode_selector.setEnabled(active and not self._running and not self._config_busy)

    def set_runtime_state(self, state: RuntimeState) -> None:
        self._running = runtime_active(state)
        self.config_editor.set_runtime_active(self._running)
        if self.album_editor is not None:
            if state == "running":
                self.album_editor.clear_snapshots()
            self.album_editor.set_runtime_active(self._running)
        self._refresh_modes()
        for tool_row in self._tool_rows:
            tool_row.state_changed.emit(state)

    @Slot(object)
    def append_log(self, entry: LogEntry) -> None:
        self.log_viewer.append_entry(entry)

    def goto_config_page(self) -> None:
        self.switchTo(self.config_page)

    def goto_album_page(self) -> None:
        if self.album_page is not None:
            self.switchTo(self.album_page)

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
        return self.release_notes.installed_visible

    @property
    def has_open_available_notes_dialog(self) -> bool:
        return self.release_notes.available_visible

    def set_current_release_notes_available(self, available: bool) -> None:
        self._has_current_release_notes = available
        if self._about_content is not None:
            self._about_content.set_current_release_notes_available(available)

    def show_release_notes_dialog(
        self, snapshot: UpdateSnapshot, *, installed_mode: bool = False
    ) -> ReleaseNotesDialog:
        return self.release_notes.show(
            snapshot,
            installed=installed_mode,
            dismissed_version=self._dismissed_version,
            progress=self._update_progress,
        )

    def set_dismissed_version(self, version: str | None) -> None:
        self._dismissed_version = version
        self.release_notes.set_dismissed_version(version)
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
        self.release_notes.set_update_state(snapshot)

        if state != "checking":
            self._sync_update_badge()

    @Slot(object)
    def set_update_progress(self, progress: DownloadProgress) -> None:
        if self._update_state.state != "downloading":
            return
        self._update_progress = progress
        if self._about_content is not None:
            self._about_content.set_update_progress(progress)
        self.release_notes.set_update_progress(progress)

    def _move_to_screen_center(self) -> None:
        geometry = self.screen().availableGeometry()
        frame = self.frameGeometry()
        frame.moveCenter(geometry.center())
        self.move(frame.topLeft())

    @staticmethod
    def _point_on_visible_screen(point: QPoint) -> bool:
        return any(screen.availableGeometry().contains(point) for screen in QApplication.screens())

    def _load_window_properties(self) -> None:
        size = self._window_state.size
        if size is not None and size[0] > 200 and size[1] > 120:
            self.resize(*size)

        position = self._window_state.top_left
        if position is not None and self._point_on_visible_screen(QPoint(*position)):
            self.move(*position)
        else:
            self._move_to_screen_center()

    @property
    def can_show_notification(self) -> bool:
        return (
            self.isVisible()
            and not self.isMinimized()
            and not self.release_notes.blocks_notifications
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
        point = self.pos()
        self._window_state.top_left = (point.x(), point.y())
        self._window_state.size = (self.width(), self.height())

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
