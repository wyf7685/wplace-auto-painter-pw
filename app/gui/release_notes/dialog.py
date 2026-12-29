from collections.abc import Callable
from typing import LiteralString, override

from qfluentwidgets import MessageBoxBase
lazy from PySide6.QtCore import QSignalBlocker, Qt
lazy from PySide6.QtGui import QCloseEvent
lazy from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget
lazy from qfluentwidgets import (
    CaptionLabel,
    CheckBox,
    FluentIcon,
    ProgressBar,
    PushButton,
    SegmentedWidget,
    SubtitleLabel,
)

lazy from app.const import REPOSITORY_RELEASES_URL
lazy from app.i18n import tr, tr_lazy

from ..signals import TypedSignal
lazy from ..theme import colors, set_label_color
lazy from ..update import (
    ACTIONABLE_UPDATE_STATES,
    UPDATE_BUTTON_ACTION_MAP,
    DownloadDetails,
    DownloadProgress,
    UpdateErrorDetail,
    UpdateSnapshot,
    is_intermediate,
)
lazy from ..widgets import NoticeBanner, configure_dialog_footer
lazy from .browser import StyledMarkdownBrowser, is_safe_https_url, open_safe_https_url
lazy from .parsing import ReleaseSection, parse_release_sections


def _safe_release_url(url: str) -> str:
    return url if url and is_safe_https_url(url) else REPOSITORY_RELEASES_URL


class ReleaseNotesDialog(MessageBoxBase):
    """Fluent release notes dialog with top segmented tabs, Markdown view, and compact footer."""

    dismissal_changed = TypedSignal[str, bool]()

    def __init__(
        self,
        parent: QWidget,
        snapshot: UpdateSnapshot,
        *,
        installed_mode: bool = False,
        on_update: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._snapshot = snapshot
        self._dismissed_version: str | None = None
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

        self.open_release_button = PushButton(FluentIcon.LINK, "", self.widget)
        self.open_release_button.clicked.connect(self._open_release_url)
        header_layout.addWidget(self.open_release_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.viewLayout.addLayout(header_layout)

        self._bridge_banner = NoticeBanner("neutral", self.widget)
        self._bridge_banner.hide()
        self.viewLayout.addWidget(self._bridge_banner)

        self.section_tabs = SegmentedWidget(self.widget)
        self.section_tabs.setObjectName("ReleaseNotesSectionTabs")
        self.viewLayout.addWidget(self.section_tabs)

        self.notes_browser = StyledMarkdownBrowser(self.widget)
        self.notes_browser.setObjectName("ReleaseNotesDialogBrowser")
        self.notes_browser.setMinimumHeight(340)
        self.viewLayout.addWidget(self.notes_browser, stretch=1)

        self._progress_box = QWidget(self.widget)
        progress_layout = QVBoxLayout(self._progress_box)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(5)
        self.progress_bar = ProgressBar(self._progress_box)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.hide()
        progress_layout.addWidget(self.progress_bar)
        self.download_details = DownloadDetails(self._progress_box)
        progress_layout.addWidget(self.download_details)
        self._progress_box.hide()
        self.viewLayout.addWidget(self._progress_box)

        self.do_not_remind_checkbox = CheckBox("", self.buttonGroup)
        self._translate_controls()
        self.do_not_remind_checkbox.toggled.connect(self._on_do_not_remind_toggled)
        self.status_label = CaptionLabel("", self.buttonGroup)
        set_label_color(self.status_label, colors.TEXT_MUTED)
        self._configure_footer_layout()

        self.yesButton.clicked.disconnect()
        self._pressed_primary: tuple[str, str] | None = None
        self.yesButton.pressed.connect(self._remember_primary)
        self.yesButton.clicked.connect(self._on_primary_clicked)

        self.set_content(snapshot, installed_mode=installed_mode, on_update=on_update)

    def _configure_footer_layout(self) -> None:
        configure_dialog_footer(
            self,
            left_widgets=(self.do_not_remind_checkbox, self.status_label),
            yes_min_width=116,
            cancel_min_width=96,
        )

    def _open_release_url(self) -> None:
        open_safe_https_url(_safe_release_url(self._snapshot.release_url))

    def _on_do_not_remind_toggled(self, checked: bool) -> None:
        if self._snapshot.version and not self._installed_mode:
            self.dismissal_changed.emit(self._snapshot.version, checked)

    def set_dismissed_version(self, version: str | None) -> None:
        self._dismissed_version = version
        checked = bool(self._snapshot.version) and version == self._snapshot.version
        with QSignalBlocker(self.do_not_remind_checkbox):
            self.do_not_remind_checkbox.setChecked(checked)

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
            empty_placeholder=tr_lazy("update.release_notes.empty"),
        )
        self.notes_browser.verticalScrollBar().setValue(0)

    def _primary_action(self) -> LiteralString:
        if self._installed_mode or self._on_update is None:
            return "close"
        state = self._snapshot.state
        if state in ACTIONABLE_UPDATE_STATES or (state == "error" and self._snapshot.version):
            return UPDATE_BUTTON_ACTION_MAP[state]
        return "close"

    def _remember_primary(self) -> None:
        self._pressed_primary = self._primary_action(), self._snapshot.version

    def _on_primary_clicked(self) -> None:
        pressed, self._pressed_primary = self._pressed_primary, None
        action = self._primary_action()
        if pressed != (action, self._snapshot.version):
            return
        if action == "close":
            self.accept()
            return
        if self._on_update is not None:
            if self._snapshot.state == "ready":
                self.accept()
            self._on_update()

    def _clear_section_tabs(self) -> None:
        # QFluentWidgets Pivot.clear() calls global qrouter.remove(), which touches unrelated deleted StackedWidgets.
        self.section_tabs.slideAni.stop()
        for item in self.section_tabs.items.values():
            self.section_tabs.hBoxLayout.removeWidget(item)
            item.hide()
            item.deleteLater()
        self.section_tabs.items.clear()
        self.section_tabs._currentRouteKey = None  # noqa: SLF001

    @staticmethod
    def _section_title(section: ReleaseSection) -> str:
        return section.title or tr("update.release_notes.all_sections")

    def _rebuild_sections(self, release_notes: str) -> None:
        self._sections = parse_release_sections(release_notes)
        self._clear_section_tabs()
        for idx, section in enumerate(self._sections):
            self.section_tabs.addItem(
                routeKey=f"section-{idx}",
                text=self._section_title(section),
                onClick=lambda _checked=False, row=idx: self.select_section(row),
            )

        self.section_tabs.setVisible(len(self._sections) > 1)
        if self._sections:
            self.select_section(0)
        else:
            self.notes_browser.set_markdown(release_notes, empty_placeholder=tr_lazy("update.release_notes.empty"))
            self.notes_browser.verticalScrollBar().setValue(0)

    def _sync_bridge_banner(self, percent: int = 0) -> bool:
        snapshot = self._snapshot
        intermediate = (
            not self._installed_mode
            and is_intermediate(snapshot.version, snapshot.latest_version)
            and snapshot.state in ACTIONABLE_UPDATE_STATES
        )
        if not intermediate:
            self._bridge_banner.hide()
            self._bridge_banner.label.clear()
            return False
        phase = "verifying" if self.download_details.verifying else snapshot.state
        self._bridge_banner.label.setText(
            tr(
                f"update.intermediate.{phase}",
                version=snapshot.version,
                latest=snapshot.latest_version,
                percent=percent,
            )
        )
        self._bridge_banner.show()
        return True

    def set_content(
        self,
        snapshot: UpdateSnapshot,
        *,
        installed_mode: bool,
        on_update: Callable[[], None] | None,
    ) -> None:
        previous = self._snapshot
        self._snapshot = snapshot
        self._installed_mode = installed_mode
        self._on_update = None if installed_mode else on_update
        self._sync_title()
        if (
            not self._sections
            or snapshot.version != previous.version
            or snapshot.release_notes != previous.release_notes
        ):
            self._rebuild_sections(snapshot.release_notes)
        self.download_details.set_progress(None)
        if not installed_mode and snapshot.state == "downloading":
            self.progress_bar.setValue(0)
        self.set_dismissed_version(self._dismissed_version)
        self._sync_state_controls()

    def _sync_title(self) -> None:
        key = "update.release_notes.updated_title" if self._installed_mode else "update.release_notes.title"
        title = tr(key, version=self._snapshot.version)
        self.setWindowTitle(title)
        self.title_label.setText(title)

    def set_installed_status(self, error: UpdateErrorDetail | None = None) -> None:
        placeholder = (
            tr_lazy("update.release_notes.loading", version=self._snapshot.version)
            if error is None
            else tr_lazy("update.release_notes.load_failed", detail=error)
        )
        self.notes_browser.set_markdown("", empty_placeholder=placeholder)

    def _translate_controls(self) -> None:
        self.open_release_button.setText(tr("update.releases"))
        self.do_not_remind_checkbox.setText(tr("update.release_notes.do_not_remind"))

    def retranslate(self) -> None:
        self._translate_controls()
        self._sync_title()
        self.download_details.retranslate()
        for idx, section in enumerate(self._sections):
            if not section.title:
                self.section_tabs.items[f"section-{idx}"].setText(self._section_title(section))
        self.notes_browser.retranslate()
        self._sync_state_controls()

    def set_update_state(self, snapshot: UpdateSnapshot) -> None:
        if self._installed_mode:
            return
        previous = self._snapshot
        if not snapshot.version or snapshot.version == previous.version:
            # State-only updates must not discard the displayed release or its selected section.
            latest = snapshot.latest_version
            if not latest and snapshot.state in ACTIONABLE_UPDATE_STATES:
                latest = previous.latest_version
            version = snapshot.version or previous.version
            notes = snapshot.release_notes or previous.release_notes
            url = snapshot.release_url or previous.release_url
            if (
                version != snapshot.version
                or notes != snapshot.release_notes
                or latest != snapshot.latest_version
                or url != snapshot.release_url
            ):
                snapshot = UpdateSnapshot(snapshot.state, version, notes, latest, url)
        self.set_content(snapshot, installed_mode=False, on_update=self._on_update)

    def _sync_state_controls(self) -> None:
        snapshot = self._snapshot
        is_downloading = not self._installed_mode and snapshot.state == "downloading"
        percent = self.progress_bar.value() if is_downloading else 0
        has_bridge_banner = self._sync_bridge_banner(percent)
        action = self._primary_action()
        can_act = action != "close"
        self._progress_box.setVisible(is_downloading)
        self.progress_bar.setVisible(is_downloading)

        show_dismiss = not self._installed_mode and bool(snapshot.version) and can_act and not is_downloading
        self.do_not_remind_checkbox.setVisible(show_dismiss)

        if self._installed_mode:
            self.status_label.setText(tr("update.state.current"))
            self.status_label.show()
        elif is_downloading:
            self._sync_download_status(percent)
            self.status_label.show()
        elif show_dismiss or has_bridge_banner:
            self.status_label.clear()
            self.status_label.hide()
        else:
            self.status_label.setText(
                tr(
                    f"update.state.{snapshot.state}",
                    version=snapshot.version,
                    latest=snapshot.latest_version,
                    percent=0,
                )
            )
            self.status_label.show()

        if not can_act:
            self.cancelButton.hide()
            self.yesButton.setText(tr("update.release_notes.close"))
            self.yesButton.setEnabled(True)
            return

        self.cancelButton.show()
        self.cancelButton.setText(tr("update.release_notes.later"))
        if self.download_details.verifying:
            action = "verifying"
        action_key = f"update.action.{action}"
        self.yesButton.setText(tr(action_key, version=snapshot.version))
        self.yesButton.setEnabled(snapshot.state in {"available", "ready", "error"})

    def _sync_download_status(self, percent: int) -> None:
        key = "update.state.verifying" if self.download_details.verifying else "update.state.downloading"
        self.status_label.setText(tr(key, version=self._snapshot.version, percent=percent))

    def set_update_progress(self, progress: DownloadProgress) -> None:
        if self._installed_mode or self._snapshot.state != "downloading":
            return
        self.download_details.set_progress(progress)
        self.progress_bar.setValue(progress.percent)
        self._sync_state_controls()
