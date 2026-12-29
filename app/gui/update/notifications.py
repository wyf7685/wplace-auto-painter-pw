from collections.abc import Callable
from typing import Protocol

lazy from PySide6.QtCore import Qt
lazy from PySide6.QtWidgets import QSystemTrayIcon, QWidget
lazy from qfluentwidgets import FluentIcon, InfoBar, InfoBarPosition, PushButton

lazy from app.i18n import tr

lazy from ..release_notes import extract_release_summary
lazy from .model import UpdateErrorDetail, UpdateSnapshot, UpdateState, is_intermediate


class NotificationView(Protocol):
    @property
    def can_show_notification(self) -> bool: ...
    @property
    def has_open_available_notes_dialog(self) -> bool: ...
    def window(self) -> QWidget: ...


class UpdateNotifications:
    def __init__(
        self,
        window: NotificationView,
        show_tray_message: Callable[[str, QSystemTrayIcon.MessageIcon, int], bool],
        show_notes: Callable[[], None],
        on_banner_closed: Callable[[], None],
    ) -> None:
        self._view = window
        self._show_tray_message = show_tray_message
        self._show_notes = show_notes
        self._on_banner_closed = on_banner_closed
        self._requeued_version: str | None = None
        self._pending_version: str | None = None
        self._notified_version: str | None = None
        self._error_detail: UpdateErrorDetail | None = None
        self._error_bar: InfoBar | None = None
        self.banner: InfoBar | None = None
        self.view_button: PushButton | None = None

    @property
    def has_reminder(self) -> bool:
        return self.banner is not None or self._pending_version is not None

    def close(self) -> None:
        self._pending_version = None
        self._close_banner()
        self._close_error()

    def mark_viewed(self, version: str) -> None:
        self._notified_version = version
        self.close()

    def defer(self, *, requeue_active_banner: bool = False) -> None:
        if self.banner is not None:
            if requeue_active_banner and self._requeued_version != self._notified_version:
                self._requeued_version = self._notified_version
                self._pending_version = self._notified_version
            self._close_banner()

    def update(self, snapshot: UpdateSnapshot, dismissed: str | None) -> None:
        version = snapshot.version
        if snapshot.state is not UpdateState.AVAILABLE or not version:
            self._pending_version = None
            self._close_banner()
            return
        if self._view.has_open_available_notes_dialog:
            self.mark_viewed(version)
            return
        if version == dismissed:
            self._pending_version = None
            self._close_banner()
            return
        if version == self._notified_version:
            self._refresh_banner(snapshot)
            return
        if version == self._pending_version:
            return
        self._close_banner()
        self._pending_version = version
        parent = self._view.window()
        if not parent.isVisible() or parent.isMinimized():
            title, summary = self._message(snapshot)
            self._show_tray_message(f"{title}\n{summary}", QSystemTrayIcon.MessageIcon.Information, 10000)
        self.flush(snapshot, dismissed)

    def flush(self, snapshot: UpdateSnapshot, dismissed: str | None) -> None:
        version = self._pending_version
        if not version or not self._view.can_show_notification:
            return
        self._pending_version = None
        if snapshot.state is not UpdateState.AVAILABLE or snapshot.version != version or dismissed == version:
            return
        self._notified_version = version
        self._show_banner(*self._message(snapshot))

    @staticmethod
    def _message(snapshot: UpdateSnapshot) -> tuple[str, str]:
        version, latest = snapshot.version, snapshot.latest_version
        intermediate = is_intermediate(version, latest)
        title_key = "update.notification.intermediate_title" if intermediate else "update.notification.available_title"
        title = tr(title_key, version=version, latest=latest)
        summary = extract_release_summary(snapshot.release_notes) or tr("update.notification.available_body")
        return title, summary

    def _close_banner(self) -> None:
        self.view_button = None
        if self.banner is not None:
            bar = self.banner
            self.banner = None
            bar.close()

    def _show_banner(self, title: str, summary: str) -> None:
        self._close_banner()
        bar = InfoBar.info(
            title,
            summary,
            orient=Qt.Orientation.Vertical,
            position=InfoBarPosition.TOP_RIGHT,
            duration=15000,
            parent=self._view.window(),
        )
        view_button = PushButton(FluentIcon.DOCUMENT, tr("update.release_notes.view"), bar)
        view_button.clicked.connect(lambda: self._show_notes())
        bar.addWidget(view_button)
        self.banner = bar
        self.view_button = view_button

        def clear_ref() -> None:
            # InfoBar ignores close and defers deletion. A tray restore must not show it again.
            bar.hide()
            if self.banner is bar:
                self.banner = None
                self.view_button = None
                self._on_banner_closed()

        bar.closedSignal.connect(clear_ref)

    def show_error(self, detail: UpdateErrorDetail) -> None:
        self._close_error()
        self._error_detail = detail
        bar = InfoBar.error(
            tr("update.error.title"),
            tr("update.error.content", detail=detail),
            orient=Qt.Orientation.Horizontal,
            position=InfoBarPosition.TOP,
            duration=10000,
            parent=self._view.window(),
        )
        self._error_bar = bar
        bar.closedSignal.connect(lambda: self._clear_error(bar))

    def _clear_error(self, bar: InfoBar) -> None:
        if self._error_bar is bar:
            self._error_bar = None
            self._error_detail = None

    def _close_error(self) -> None:
        bar, self._error_bar, self._error_detail = self._error_bar, None, None
        if bar is not None:
            bar.close()

    def _refresh_banner(self, snapshot: UpdateSnapshot) -> None:
        if self.banner is not None:
            title, content = self._message(snapshot)
            if self.banner.title != title:
                self.banner.title = title
                self.banner.titleLabel.setText(title)
            if self.banner.content != content:
                self.banner.content = content
                self.banner.contentLabel.setText(content)
            self.banner.adjustSize()

    def retranslate(self, snapshot: UpdateSnapshot) -> None:
        self._refresh_banner(snapshot)
        if self.view_button is not None:
            self.view_button.setText(tr("update.release_notes.view"))
        bar = self._error_bar
        detail = self._error_detail
        if bar is not None and detail is not None:
            bar.titleLabel.setText(tr("update.error.title"))
            bar.contentLabel.setText(tr("update.error.content", detail=detail))
