from collections.abc import Callable
from typing import override

from PySide6.QtCore import Signal
lazy from PySide6.QtCore import QAbstractAnimation, QEvent, QPoint, Qt, QTimer
lazy from PySide6.QtGui import QCloseEvent, QIcon
lazy from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
lazy from qfluentwidgets import DotInfoBadge, FluentIcon, NavigationDisplayMode, NavigationItemPosition
lazy from qfluentwidgets.components.navigation.navigation_widget import NavigationTreeWidget

from app.i18n import TranslatableEnum, tr
lazy from app.const import APP_NAME

from ..signals import TypedSignal, slot
from ..widgets import FluentWindow
lazy from ..capture import CaptureDialog
lazy from ..config import ConfigEditorWidget
lazy from ..logging import AnsiLogViewer, LogEntry
lazy from ..progress import PaintStatusPage
lazy from ..release_notes import ReleaseNotesDialog, ReleaseNotesHost
lazy from ..runtime import RuntimeState, runtime_active
lazy from ..state import MainWindowState
lazy from ..update import DownloadProgress, UpdateSnapshot, UpdateState
lazy from ..widgets import retranslate_all
lazy from .about_page import AboutPage
lazy from .tool_row import ToolRowWidget


class NavigationPage(TranslatableEnum, tr_prefix="main.nav"):
    CONFIG = "config"
    STATUS = "status"
    LOGS = "logs"
    ABOUT = "about"


class MainWindow(FluentWindow):
    hidden_to_tray = Signal()
    shown = Signal()
    obscured = Signal()
    dismissal_changed = TypedSignal[str, bool]()
    reading_update_changed = TypedSignal[bool]()
    status_created = TypedSignal["PaintStatusPage"]()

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
        on_show_release_notes: Callable[[bool], None],
        window_state: MainWindowState,
    ) -> None:
        super().__init__()
        self._window_state = window_state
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
        self._status_content: PaintStatusPage | None = None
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
        self.status_page = self._build_page(None, "StatusPage")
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
                (NavigationPage.STATUS, self.status_page, FluentIcon.SPEED_HIGH, NavigationItemPosition.TOP),
                (NavigationPage.LOGS, self.logs_page, FluentIcon.DOCUMENT, NavigationItemPosition.TOP),
                (NavigationPage.ABOUT, self.about_page, FluentIcon.INFO, NavigationItemPosition.BOTTOM),
            )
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
        self.switchTo(self.config_page)

    def _open_capture(self) -> None:
        if self.config_editor.is_busy or self._allow_close or self._update_state.state is UpdateState.APPLYING:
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
        retranslate_all(
            *self._tool_rows,
            self.config_editor,
            self._status_content,
            self.log_viewer,
            self._about_content,
            self.release_notes.current,
        )

    def _build_page(self, content: QWidget | None, name: str) -> QWidget:
        page = QWidget(self)
        page.setObjectName(name)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 14, 20, 18)
        layout.setSpacing(12)
        layout.addWidget(self._create_tool_row())
        if content is not None:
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

        self._tool_rows.append(tool_row)
        return tool_row

    @override
    def switchTo(self, interface: QWidget) -> None:
        if interface is self.status_page and self._status_content is None:
            self._status_content = PaintStatusPage(
                self.status_page,
                on_open_config=self.goto_config_page,
                on_open_logs=self.goto_logs_page,
            )
            layout = self.status_page.layout()
            assert isinstance(layout, QVBoxLayout)
            layout.addWidget(self._status_content, 1)
            self.status_created.emit(self._status_content)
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

    def set_runtime_state(self, state: RuntimeState) -> None:
        self.config_editor.set_runtime_active(runtime_active(state))
        for tool_row in self._tool_rows:
            tool_row.set_runtime_state(state)

    @slot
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
            state in (UpdateState.AVAILABLE, UpdateState.DOWNLOADING, UpdateState.READY)
            and not dismissed
            and self.stackedWidget.currentWidget() is not self.about_page
        )
        self._update_badge.setVisible(visible)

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
