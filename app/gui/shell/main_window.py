from collections.abc import Callable
from datetime import UTC, datetime
from typing import override

from PySide6.QtCore import Signal, Slot
lazy from PySide6.QtCore import QAbstractAnimation, QEvent, QPoint, Qt, QTimer
lazy from PySide6.QtGui import QCloseEvent, QColor, QIcon
lazy from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
lazy from qfluentwidgets import (
    DotInfoBadge,
    FluentIcon,
    NavigationDisplayMode,
    NavigationItemPosition,
    PushButton,
    TransparentPushButton,
)
lazy from qfluentwidgets.components.navigation.navigation_widget import NavigationTreeWidget

from app.i18n import TranslatableEnum, tr
lazy from app.const import APP_NAME
lazy from app.wplace.album import is_album_active
lazy from app.wplace.album.model import END, START

from ..signals import TypedSignal, slot
from ..widgets import FluentWindow
lazy from ..album import AlbumPage
lazy from ..capture import CaptureDialog
lazy from ..config import ConfigEditorWidget
lazy from ..logging import AnsiLogViewer, LogEntry
lazy from ..release_notes import ReleaseNotesDialog, ReleaseNotesHost
lazy from ..runtime import RUN_MODES, RunMode, RuntimeState, runtime_active
lazy from ..state import MainWindowState
lazy from ..theme import colors
lazy from ..update import DownloadProgress, UpdateSnapshot, UpdateState
lazy from ..widgets import NoticeBanner, retranslate_all
lazy from .about_page import AboutPage
lazy from .tool_row import ToolRowWidget


class NavigationPage(TranslatableEnum, tr_prefix="main.nav"):
    CONFIG = "config"
    ALBUM = "album"
    LOGS = "logs"
    ABOUT = "about"


class MainWindow(FluentWindow):
    hidden_to_tray = Signal()
    shown = Signal()
    obscured = Signal()
    dismissal_changed = TypedSignal[str, bool]()
    reading_update_changed = TypedSignal[bool]()
    mode_changed = TypedSignal["RunMode"]()
    album_guide_dismissed = Signal()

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
        self.run_mode = RunMode.PAINT
        self._running = False
        self._config_busy = False
        self._album_guide_dismissed = True
        self._album_guide_banner: NoticeBanner | None = None
        self._album_guide_open_btn: PushButton | None = None
        self._album_guide_dismiss_btn: TransparentPushButton | None = None
        self._album_badge: DotInfoBadge | None = None
        self._about_content: AboutPage | None = None
        self.release_notes = ReleaseNotesHost(
            self, on_update, self.dismissal_changed.emit, self.shown.emit, self.reading_update_changed.emit
        )
        self._has_current_release_notes = False
        self._update_state = UpdateSnapshot(UpdateState.IDLE)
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
            self.album_editor.combined_mode_requested.connect(self._select_combined_mode)
            self.album_page = self._build_page(self.album_editor, "AlbumPage")
            self._install_album_guide_banner()
        self.logs_page = self._build_page(self.log_viewer, "LogsPage")
        self.about_page = QWidget(self)
        self.about_page.setObjectName("AboutPage")

        # Only non-empty initial text installs NavigationToolTipFilter; setToolTip() alone cannot add it later.
        self._capture_item = self.navigationInterface.addItem(
            "CaptureImage",
            FluentIcon.CAMERA,
            " ",
            onClick=self._open_capture,
            selectable=False,
            position=NavigationItemPosition.BOTTOM,
            tooltip=" ",
        )
        self._navigation_items: dict[NavigationPage, NavigationTreeWidget] = {
            page: self.addSubInterface(widget, icon, " ", position=position)
            for page, widget, icon, position in (
                (NavigationPage.CONFIG, self.config_page, FluentIcon.SETTING, NavigationItemPosition.TOP),
                (NavigationPage.ALBUM, self.album_page, FluentIcon.ALBUM, NavigationItemPosition.TOP),
                (NavigationPage.LOGS, self.logs_page, FluentIcon.DOCUMENT, NavigationItemPosition.TOP),
                (NavigationPage.ABOUT, self.about_page, FluentIcon.INFO, NavigationItemPosition.BOTTOM),
            )
            if widget is not None
        }
        self._translate_navigation()

        self._update_badge: DotInfoBadge = DotInfoBadge.error(
            parent=self._navigation_items[NavigationPage.ABOUT].itemWidget
        )
        self._update_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        # The icon stays at the left edge even when navigation expands.
        self._update_badge.setFixedSize(7, 7)
        self._update_badge.move(26, 3)
        self._update_badge.hide()
        if self.album_page is not None:
            dot_color = colors.PILLS["info"].dot
            self._album_badge = DotInfoBadge.custom(
                QColor(dot_color.light),
                QColor(dot_color.dark),
                parent=self._navigation_items[NavigationPage.ALBUM].itemWidget,
            )
            self._album_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self._album_badge.setFixedSize(7, 7)
            self._album_badge.move(26, 3)
            self._album_badge.hide()
            self._translate_album_guide()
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

    def _open_capture(self) -> None:
        if self._config_busy or self._allow_close or self._update_state.state is UpdateState.APPLYING:
            return

        def show_dialog() -> None:
            dialog = CaptureDialog(self)
            try:
                dialog.exec()
            finally:
                dialog.deleteLater()

        self.config_editor.run_modal(show_dialog)

    def _adjust_nav_expand_width(self) -> None:
        items = (*self._navigation_items.values(), self._capture_item)
        max_width = max(item.itemWidget.fontMetrics().horizontalAdvance(item.text()) for item in items)
        width = max_width + 80
        self.navigationInterface.setExpandWidth(width)
        panel = self.navigationInterface.panel
        if panel.displayMode not in (NavigationDisplayMode.EXPAND, NavigationDisplayMode.MENU):
            return

        # setExpandWidth only updates the sizes used on the next expansion.
        for item in items:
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
        capture = tr("capture.title")
        self._capture_item.setText(capture)
        self._capture_item.setToolTip(capture)
        for page, item in self._navigation_items.items():
            text = tr(page.tr_key())
            item.setText(text)
            item.setToolTip(text)
        self._adjust_nav_expand_width()

    def retranslate(self) -> None:
        self._translate_navigation()
        self._translate_album_guide()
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
        if self.album_page is not None and interface is self.album_page:
            self._dismiss_album_guide()
        self._sync_album_guidance()

    def _install_album_guide_banner(self) -> None:
        banner = NoticeBanner("info", self.config_page)
        open_btn = PushButton(FluentIcon.ALBUM, "", banner)
        open_btn.setObjectName("albumGuideOpenButton")
        open_btn.clicked.connect(self.goto_album_page)
        dismiss_btn = TransparentPushButton(FluentIcon.CLOSE, "", banner)
        dismiss_btn.setObjectName("albumGuideDismissButton")
        dismiss_btn.clicked.connect(self._dismiss_album_guide)
        banner.row.addWidget(open_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
        banner.row.addWidget(dismiss_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
        banner.hide()
        layout = self.config_page.layout()
        assert isinstance(layout, QVBoxLayout)
        layout.insertWidget(1, banner)
        self._album_guide_banner = banner
        self._album_guide_open_btn = open_btn
        self._album_guide_dismiss_btn = dismiss_btn

    def _translate_album_guide(self) -> None:
        if self._album_guide_banner is None:
            return
        self._album_guide_banner.label.setText(tr("album.guide.config.message"))
        assert self._album_guide_open_btn is not None
        assert self._album_guide_dismiss_btn is not None
        self._album_guide_open_btn.setText(tr("album.guide.config.open"))
        self._album_guide_dismiss_btn.setText(tr("album.guide.config.dismiss"))

    def set_album_guide_dismissed(self, dismissed: bool) -> None:
        self._album_guide_dismissed = bool(dismissed)
        self._sync_album_guidance()

    def _dismiss_album_guide(self) -> None:
        if self._album_guide_dismissed:
            return
        self._album_guide_dismissed = True
        self._sync_album_guidance()
        self.album_guide_dismissed.emit()

    def _sync_album_guidance(self) -> None:
        active = self.album_editor is not None and is_album_active()
        if self._album_guide_banner is not None:
            show_banner = (
                active and not self._album_guide_dismissed and not self._running and self.run_mode is RunMode.PAINT
            )
            self._album_guide_banner.setVisible(show_banner)
        if self._album_badge is not None:
            show_badge = (
                active and not self._album_guide_dismissed and self.stackedWidget.currentWidget() is not self.album_page
            )
            self._album_badge.setVisible(show_badge)

    @property
    def has_album_badge(self) -> bool:
        return self._album_badge is not None and not self._album_badge.isHidden()

    @property
    def has_album_guide_banner(self) -> bool:
        return self._album_guide_banner is not None and not self._album_guide_banner.isHidden()

    def _select_combined_mode(self) -> None:
        self._choose_mode(RUN_MODES.index(RunMode.COMBINED))

    @Slot(int)
    def _choose_mode(self, index: int) -> None:
        if index < 0 or RUN_MODES[index] is self.run_mode:
            return
        if not self._running and not self._config_busy and is_album_active():
            self.set_mode(RUN_MODES[index])
            if self.run_mode is not RunMode.PAINT:
                self._dismiss_album_guide()
            self.mode_changed.emit(self.run_mode)
        else:
            self.set_mode(self.run_mode)

    def set_mode(self, mode: RunMode) -> None:
        self.run_mode = mode
        for row in self._tool_rows:
            row.mode_selector.setCurrentIndex(RUN_MODES.index(mode))
        if self.album_editor is not None:
            self.album_editor.set_run_mode(mode)
        self._sync_album_guidance()

    def set_config_busy(self, busy: bool) -> None:
        self._config_busy = busy
        self._refresh_modes()

    def _refresh_modes(self) -> None:
        active = self.album_editor is not None and is_album_active()
        if not active and not self._running and self.run_mode is not RunMode.PAINT:
            self.set_mode(RunMode.PAINT)
        for row in self._tool_rows:
            row.mode_selector.setVisible(active or (self._running and self.run_mode is not RunMode.PAINT))
            row.mode_selector.setEnabled(active and not self._running and not self._config_busy)
        self._sync_album_guidance()

    def set_runtime_state(self, state: RuntimeState) -> None:
        self._running = runtime_active(state)
        self.config_editor.set_runtime_active(self._running)
        if self.album_editor is not None:
            if state is RuntimeState.RUNNING:
                self.album_editor.clear_snapshots()
            self.album_editor.set_runtime_active(self._running)
        self._refresh_modes()
        for tool_row in self._tool_rows:
            tool_row.set_runtime_state(state)

    @slot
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
            state in (UpdateState.AVAILABLE, UpdateState.DOWNLOADING, UpdateState.READY)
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
        if state is UpdateState.APPLYING or self._update_state.state is UpdateState.APPLYING:
            self.config_page.setEnabled(state is not UpdateState.APPLYING)
            if self.album_page is not None:
                self.album_page.setEnabled(state is not UpdateState.APPLYING)
        self._update_state = snapshot
        self._update_progress = None
        if self._about_content is not None:
            self._about_content.set_update_state(snapshot)
        self.release_notes.set_update_state(snapshot)

        if state is not UpdateState.CHECKING:
            self._sync_update_badge()

    @slot
    def set_update_progress(self, progress: DownloadProgress) -> None:
        if self._update_state.state is not UpdateState.DOWNLOADING:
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
        first_show = not self._window_properties_loaded
        if first_show:
            self._load_window_properties()
            self._window_properties_loaded = True
        self.show()
        # The initial resize event can collapse the panel on narrower windows.
        if first_show and self._window_state.sidebar_expanded:
            self.navigationInterface.expand(useAni=False)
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
        panel = self.navigationInterface.panel
        if panel.expandAni.state() == QAbstractAnimation.State.Running:
            # The display mode stays expanded until the collapse animation finishes.
            self._window_state.sidebar_expanded = bool(panel.expandAni.property("expand"))
        else:
            self._window_state.sidebar_expanded = panel.displayMode in (
                NavigationDisplayMode.EXPAND,
                NavigationDisplayMode.MENU,
            )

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
