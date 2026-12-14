from typing import override
lazy import contextlib
lazy from collections.abc import Callable

from PySide6.QtCore import Signal
from qfluentwidgets import MessageBoxBase
lazy from PySide6.QtCore import Qt, QUrl
lazy from PySide6.QtGui import QCloseEvent
lazy from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QWidget
lazy from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CheckBox,
    FluentIcon,
    IconWidget,
    InfoBarIcon,
    ProgressBar,
    PushButton,
    SegmentedWidget,
    SubtitleLabel,
    isDarkTheme,
    qconfig,
)

lazy from app.const import REPOSITORY_RELEASES_URL
lazy from app.i18n import tr

lazy from ..update import (
    ACTIONABLE_UPDATE_STATES,
    UPDATE_BUTTON_ACTION_MAP,
    UpdateSnapshot,
    UpdateState,
    download_percent,
    is_intermediate,
)
lazy from .browser import StyledMarkdownBrowser, is_safe_https_url, open_safe_https_url
lazy from .parsing import ReleaseSection, parse_release_sections


def _safe_release_url(url: str) -> str:
    return url if url and is_safe_https_url(QUrl(url)) else REPOSITORY_RELEASES_URL


class ReleaseNotesDialog(MessageBoxBase):
    """Fluent release notes dialog with top segmented tabs, Markdown view, and compact footer."""

    dismissal_changed = Signal(str, bool)

    def __init__(
        self,
        parent: QWidget,
        *,
        version: str,
        release_notes: str,
        state: UpdateState = "current",
        latest_version: str = "",
        release_url: str = "",
        installed_mode: bool = False,
        on_update: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._version = ""
        self._dismissed_version: str | None = None
        self._release_notes = ""
        self._state: UpdateState = state
        self._latest_version = latest_version
        self._release_url = _safe_release_url(release_url)
        self._installed_mode = installed_mode
        self._on_update = on_update
        self._is_closing = False
        self._sections: list[ReleaseSection] = []

        self.widget.setMinimumSize(660, 530)
        self.viewLayout.setSpacing(12)

        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(10)

        window_icon = parent.window().windowIcon()
        if not window_icon.isNull():
            icon_label = QLabel(self.widget)
            icon_label.setFixedSize(26, 26)
            icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            icon_label.setPixmap(window_icon.pixmap(24, 24))
            header_layout.addWidget(icon_label, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.title_label = SubtitleLabel("", self.widget)
        header_layout.addWidget(self.title_label, stretch=1, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.open_release_button = PushButton(FluentIcon.LINK, tr("about.releases"), self.widget)
        self.open_release_button.clicked.connect(self._open_release_url)
        header_layout.addWidget(self.open_release_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.viewLayout.addLayout(header_layout)

        self._bridge_banner = QFrame(self.widget)
        self._bridge_banner.setObjectName("ReleaseBridgeBanner")
        banner_layout = QHBoxLayout(self._bridge_banner)
        banner_layout.setContentsMargins(12, 9, 12, 9)
        banner_layout.setSpacing(10)
        self._bridge_icon = IconWidget(InfoBarIcon.WARNING, self._bridge_banner)
        self._bridge_icon.setFixedSize(16, 16)
        banner_layout.addWidget(self._bridge_icon, alignment=Qt.AlignmentFlag.AlignVCenter)
        self._bridge_text_label = BodyLabel("", self._bridge_banner)
        self._bridge_text_label.setWordWrap(True)
        banner_layout.addWidget(self._bridge_text_label, stretch=1)
        self._bridge_banner.hide()
        self.viewLayout.addWidget(self._bridge_banner)

        self.section_tabs = SegmentedWidget(self.widget)
        self.section_tabs.setObjectName("ReleaseNotesSectionTabs")
        self.viewLayout.addWidget(self.section_tabs)

        self.notes_browser = StyledMarkdownBrowser(self.widget)
        self.notes_browser.setObjectName("ReleaseNotesDialogBrowser")
        self.notes_browser.setMinimumHeight(340)
        self.viewLayout.addWidget(self.notes_browser, stretch=1)

        self.progress_bar = ProgressBar(self.widget)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.hide()
        self.viewLayout.addWidget(self.progress_bar)

        self.do_not_remind_checkbox = CheckBox(tr("update.release_notes.do_not_remind"), self.buttonGroup)
        self.do_not_remind_checkbox.toggled.connect(self._on_do_not_remind_toggled)
        self.status_label = CaptionLabel("", self.buttonGroup)
        self._configure_footer_layout()

        qconfig.themeChanged.connect(self._apply_banner_theme)
        self.destroyed.connect(self._disconnect_theme)
        self._apply_banner_theme()

        self.yesButton.clicked.disconnect()
        self.yesButton.clicked.connect(self._on_primary_clicked)

        self.set_content(
            state=state,
            version=version,
            release_notes=release_notes,
            latest_version=latest_version,
            release_url=release_url,
            installed_mode=installed_mode,
        )

    def _configure_footer_layout(self) -> None:
        while self.buttonLayout.count():
            self.buttonLayout.takeAt(0)
        self.buttonLayout.setContentsMargins(24, 14, 24, 14)
        self.buttonLayout.setSpacing(10)
        self.buttonLayout.addWidget(self.do_not_remind_checkbox, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.buttonLayout.addWidget(self.status_label, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.buttonLayout.addStretch(1)
        self.cancelButton.setMinimumWidth(96)
        self.yesButton.setMinimumWidth(116)
        self.buttonLayout.addWidget(self.cancelButton, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.buttonLayout.addWidget(self.yesButton, alignment=Qt.AlignmentFlag.AlignVCenter)

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._apply_banner_theme)

    def _apply_banner_theme(self, *_args: object) -> None:
        dark = isDarkTheme()
        bg = "rgba(255, 255, 255, 0.045)" if dark else "rgba(0, 0, 0, 0.03)"
        border = "rgba(255, 255, 255, 0.10)" if dark else "rgba(0, 0, 0, 0.09)"
        fg = "#e6edf3" if dark else "#1f2328"
        muted = "#9ca3af" if dark else "#6b7280"
        self._bridge_banner.setStyleSheet(
            f"QFrame#ReleaseBridgeBanner {{ background-color: {bg}; border: 1px solid {border}; border-radius: 6px; }}"
        )
        self._bridge_text_label.setStyleSheet(f"color: {fg}; background: transparent;")
        self.status_label.setStyleSheet(f"color: {muted}; background: transparent;")

    def _open_release_url(self) -> None:
        open_safe_https_url(self._release_url)

    def _on_do_not_remind_toggled(self, checked: bool) -> None:
        if self._version and not self._installed_mode:
            self.dismissal_changed.emit(self._version, checked)

    def set_dismissed_version(self, version: str | None) -> None:
        self._dismissed_version = version
        self.do_not_remind_checkbox.blockSignals(True)
        self.do_not_remind_checkbox.setChecked(bool(self._version) and version == self._version)
        self.do_not_remind_checkbox.blockSignals(False)

    @property
    def is_closing(self) -> bool:
        return self._is_closing

    @property
    def is_installed_mode(self) -> bool:
        return self._installed_mode

    @override
    def done(self, code: int) -> None:
        self._is_closing = True
        super().done(code)

    @override
    def closeEvent(self, e: QCloseEvent) -> None:
        self._is_closing = True
        super().closeEvent(e)

    @property
    def section_count(self) -> int:
        return len(self._sections)

    def select_section(self, index: int) -> None:
        if not (0 <= index < len(self._sections)):
            return
        self.section_tabs.setCurrentItem(f"section-{index}")
        self.notes_browser.set_markdown(
            self._sections[index].markdown,
            empty_placeholder=tr("update.release_notes.empty"),
        )
        self.notes_browser.verticalScrollBar().setValue(0)

    def _on_primary_clicked(self) -> None:
        if self._installed_mode or self._on_update is None or self._state not in {"available", "ready", "error"}:
            self.accept()
            return
        if self._state in {"available", "error"}:
            self._on_update()
            return
        self.accept()
        self._on_update()

    def _clear_section_tabs(self) -> None:
        # QFluentWidgets Pivot.clear() touches global qrouter entries for unrelated widgets.
        self.section_tabs.slideAni.stop()
        for item in self.section_tabs.items.values():
            self.section_tabs.hBoxLayout.removeWidget(item)
            item.hide()
            item.deleteLater()
        self.section_tabs.items.clear()
        self.section_tabs._currentRouteKey = None  # noqa: SLF001

    def _rebuild_sections(self, release_notes: str) -> None:
        self._sections = parse_release_sections(
            release_notes,
            all_title=tr("update.release_notes.all_sections"),
        )
        self._clear_section_tabs()
        for idx, section in enumerate(self._sections):
            self.section_tabs.addItem(
                routeKey=f"section-{idx}",
                text=section.title,
                onClick=lambda _checked=False, row=idx: self.select_section(row),
            )

        self.section_tabs.setVisible(len(self._sections) > 1)
        if self._sections:
            self.select_section(0)
        else:
            self.notes_browser.set_markdown(release_notes, empty_placeholder=tr("update.release_notes.empty"))
            self.notes_browser.verticalScrollBar().setValue(0)

    def _sync_bridge_banner(self, percent: int = 0) -> bool:
        intermediate = (
            not self._installed_mode
            and is_intermediate(self._version, self._latest_version)
            and self._state in ACTIONABLE_UPDATE_STATES
        )
        if not intermediate:
            self._bridge_banner.hide()
            self._bridge_text_label.clear()
            return False
        self._bridge_text_label.setText(
            tr(
                f"update.intermediate.{self._state}",
                version=self._version,
                latest=self._latest_version,
                percent=percent,
            )
        )
        self._bridge_banner.show()
        return True

    def set_content(
        self,
        *,
        state: UpdateState,
        version: str,
        release_notes: str,
        latest_version: str = "",
        release_url: str = "",
        installed_mode: bool = False,
        on_update: Callable[[], None] | None = None,
    ) -> None:
        notes_changed = release_notes != self._release_notes or version != self._version or not self._sections
        self._state = state
        self._version = version
        self._release_notes = release_notes
        self._latest_version = latest_version
        self._release_url = _safe_release_url(release_url)
        self._installed_mode = installed_mode
        self._on_update = None if installed_mode else (on_update if on_update is not None else self._on_update)

        title_key = "update.release_notes.updated_title" if installed_mode else "update.release_notes.title"
        title_text = tr(title_key, version=version)
        self.setWindowTitle(title_text)
        self.title_label.setText(title_text)

        if notes_changed:
            self._rebuild_sections(release_notes)
        self._sync_state_controls()

    def set_update_state(self, snapshot: UpdateSnapshot) -> None:
        if self._installed_mode:
            return
        if snapshot.version and snapshot.version != self._version:
            self.set_content(
                state=snapshot.state,
                version=snapshot.version,
                release_notes=snapshot.release_notes,
                latest_version=snapshot.latest_version,
                release_url=snapshot.release_url,
                installed_mode=False,
            )
            return
        self._state = snapshot.state
        if snapshot.latest_version or snapshot.state not in ACTIONABLE_UPDATE_STATES:
            self._latest_version = snapshot.latest_version
        if snapshot.release_url:
            self._release_url = _safe_release_url(snapshot.release_url)
        if snapshot.release_notes and snapshot.release_notes != self._release_notes:
            self._release_notes = snapshot.release_notes
            self._rebuild_sections(snapshot.release_notes)
        self._sync_state_controls()

    def _sync_state_controls(self) -> None:
        has_bridge_banner = self._sync_bridge_banner()
        can_act = (
            not self._installed_mode
            and self._on_update is not None
            and (self._state in ACTIONABLE_UPDATE_STATES or (self._state == "error" and bool(self._version)))
        )
        is_downloading = not self._installed_mode and self._state == "downloading"
        self.progress_bar.setVisible(is_downloading)
        if is_downloading:
            self.progress_bar.setValue(0)

        show_dismiss = not self._installed_mode and bool(self._version) and can_act and not is_downloading
        self.do_not_remind_checkbox.setVisible(show_dismiss)
        self.set_dismissed_version(self._dismissed_version)

        if self._installed_mode:
            self.status_label.setText(tr("update.state.current"))
            self.status_label.show()
        elif is_downloading:
            self.status_label.setText(tr("update.state.downloading", version=self._version, percent=0))
            self.status_label.show()
        elif show_dismiss or has_bridge_banner:
            self.status_label.clear()
            self.status_label.hide()
        else:
            self.status_label.setText(
                tr(f"update.state.{self._state}", version=self._version, latest=self._latest_version, percent=0)
            )
            self.status_label.show()

        if not can_act:
            self.cancelButton.hide()
            self.yesButton.setText(tr("update.release_notes.close"))
            self.yesButton.setEnabled(True)
            return

        self.cancelButton.show()
        self.cancelButton.setText(tr("update.release_notes.later"))
        action_key = f"update.action.{UPDATE_BUTTON_ACTION_MAP[self._state]}"
        self.yesButton.setText(tr(action_key, version=self._version))
        self.yesButton.setEnabled(self._state in {"available", "ready", "error"})

    def set_update_progress(self, downloaded: int, total: int) -> None:
        if self._installed_mode or self._state != "downloading":
            return
        percent = download_percent(downloaded, total)
        self._sync_bridge_banner(percent=percent)
        self.do_not_remind_checkbox.hide()
        self.status_label.setText(tr("update.state.downloading", version=self._version, percent=percent))
        self.status_label.show()
        self.progress_bar.show()
        self.progress_bar.setValue(percent)
