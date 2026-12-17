from collections.abc import Callable
from typing import LiteralString

from qfluentwidgets import SmoothScrollArea
lazy from PySide6.QtCore import Qt
lazy from PySide6.QtGui import QFont, QFontDatabase, QIcon
lazy from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget
lazy from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    ElevatedCardWidget,
    FluentIcon,
    HyperlinkCard,
    PrimaryPushSettingCard,
    ProgressBar,
    PushButton,
    SettingCard,
    SettingCardGroup,
    StrongBodyLabel,
    TitleLabel,
)

lazy from app.const import APP_NAME, REPOSITORY_RELEASES_URL, REPOSITORY_URL
lazy from app.i18n import tr
lazy from app.version import get_commit_hash, get_version_display

lazy from .release_notes import StyledMarkdownBrowser
lazy from .update import (
    ACTIONABLE_UPDATE_STATES,
    UPDATE_BUTTON_ACTION_MAP,
    UpdateSnapshot,
    download_percent,
    is_intermediate,
)


class AboutPage(SmoothScrollArea):
    def __init__(
        self,
        icon: QIcon,
        on_update: Callable[[], None],
        parent: QWidget | None = None,
        *,
        on_show_release_notes: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_update = on_update
        self._on_show_release_notes = on_show_release_notes
        self._download_content: tuple[LiteralString, str, str] | None = None
        self.setObjectName("AboutPage")
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet("QScrollArea#AboutPage { border: none; background: transparent; }")
        self.viewport().setStyleSheet("background: transparent;")

        content = QWidget(self)
        content.setObjectName("AboutPageContent")
        content.setStyleSheet("QWidget#AboutPageContent { background: transparent; }")
        self.setWidget(content)

        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 20, 24, 28)
        layout.setSpacing(20)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self._build_header(icon))
        layout.addWidget(self._build_application_group())
        layout.addWidget(self._build_release_notes_card())
        layout.addStretch()

    @staticmethod
    def _fixed_font() -> QFont:
        font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        font.setPointSize(10)
        return font

    def _build_header(self, icon: QIcon) -> QWidget:
        card = ElevatedCardWidget(self)
        layout = QHBoxLayout(card)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(20)

        icon_label = QLabel(card)
        icon_label.setFixedSize(68, 68)
        icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pixmap = icon.pixmap(64, 64)
        if not pixmap.isNull() and pixmap.width() < 64 and pixmap.height() < 64:
            pixmap = pixmap.scaled(
                64,
                64,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
        icon_label.setPixmap(pixmap)
        layout.addWidget(icon_label, alignment=Qt.AlignmentFlag.AlignVCenter)

        text_layout = QVBoxLayout()
        text_layout.setSpacing(5)
        text_layout.addWidget(TitleLabel(APP_NAME, card))
        text_layout.addWidget(BodyLabel(tr("about.description"), card))

        build_label = CaptionLabel(tr("about.build", version=get_version_display()), card)
        build_label.setFont(self._fixed_font())
        text_layout.addWidget(build_label)
        text_layout.addStretch()

        layout.addLayout(text_layout, stretch=1)

        self.current_release_notes_button = PushButton(
            FluentIcon.DOCUMENT,
            tr("update.release_notes.view_current"),
            card,
        )
        self.current_release_notes_button.hide()
        self.current_release_notes_button.clicked.connect(lambda: self._request_release_notes(installed=True))
        layout.addWidget(self.current_release_notes_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        return card

    def _build_application_group(self) -> SettingCardGroup:
        group = SettingCardGroup(tr("about.section.application"), self)
        commit_hash = get_commit_hash()

        if commit_hash:
            commit_card = HyperlinkCard(
                f"{REPOSITORY_URL}/commit/{commit_hash}",
                tr("about.open"),
                FluentIcon.CODE,
                tr("about.commit"),
                commit_hash,
                group,
            )
            commit_card.linkButton.setIcon(FluentIcon.LINK)
            commit_card.contentLabel.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            commit_card.contentLabel.setToolTip(commit_hash)
            commit_card.contentLabel.setFont(self._fixed_font())
        else:
            commit_card = SettingCard(
                FluentIcon.CODE,
                tr("about.commit"),
                tr("about.commit.unknown"),
                group,
            )

        repository_card = HyperlinkCard(
            REPOSITORY_URL,
            tr("about.open"),
            FluentIcon.GITHUB,
            tr("about.repository"),
            tr("about.repository.description"),
            group,
        )
        repository_card.linkButton.setIcon(FluentIcon.LINK)
        self.update_card = PrimaryPushSettingCard(
            tr("update.action.check"),
            FluentIcon.UPDATE,
            tr("update.title"),
            tr("update.state.idle"),
            group,
        )
        self.update_progress_bar = ProgressBar(self.update_card)
        self.update_progress_bar.setRange(0, 100)
        self.update_progress_bar.setMinimumWidth(240)
        self.update_progress_bar.hide()
        self.update_card.vBoxLayout.addWidget(self.update_progress_bar)
        self.update_card.clicked.connect(self._on_update)
        releases_card = HyperlinkCard(
            REPOSITORY_RELEASES_URL,
            tr("about.open"),
            FluentIcon.CLOUD_DOWNLOAD,
            tr("about.releases"),
            tr("about.releases.description"),
            group,
        )
        releases_card.linkButton.setIcon(FluentIcon.LINK)
        license_card = SettingCard(
            FluentIcon.CERTIFICATE,
            tr("about.license"),
            tr("about.license.description"),
            group,
        )

        group.addSettingCards([commit_card, self.update_card, repository_card, releases_card, license_card])
        return group

    def _build_release_notes_card(self) -> ElevatedCardWidget:
        card = ElevatedCardWidget(self)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(12)
        self.release_notes_title = StrongBodyLabel("", card)
        header_row.addWidget(self.release_notes_title, stretch=1)

        self.expand_release_notes_button = PushButton(
            FluentIcon.DOCUMENT,
            tr("update.release_notes.expand"),
            card,
        )
        self.expand_release_notes_button.setVisible(self._on_show_release_notes is not None)
        self.expand_release_notes_button.clicked.connect(lambda: self._request_release_notes(installed=False))
        header_row.addWidget(self.expand_release_notes_button)
        layout.addLayout(header_row)

        self.release_notes_browser = StyledMarkdownBrowser(card)
        self.release_notes_browser.setMinimumHeight(180)
        self.release_notes_browser.setMaximumHeight(440)
        layout.addWidget(self.release_notes_browser)

        self.release_notes_card = card
        card.hide()
        return card

    def _request_release_notes(self, *, installed: bool) -> None:
        if self._on_show_release_notes is not None:
            self._on_show_release_notes(installed)

    def set_current_release_notes_available(self, available: bool) -> None:
        self.current_release_notes_button.setVisible(available and self._on_show_release_notes is not None)

    def _set_release_notes(self, state: str, version: str, release_notes: str) -> None:
        if not version or state not in ACTIONABLE_UPDATE_STATES:
            self.release_notes_card.hide()
            self.release_notes_browser.clear_markdown()
            return

        self.release_notes_title.setText(tr("update.release_notes.title", version=version))
        self.release_notes_browser.set_markdown(
            release_notes,
            empty_placeholder=tr("update.release_notes.empty"),
        )
        self.release_notes_card.show()

    def set_update_state(self, snapshot: UpdateSnapshot) -> None:
        state, version, latest_version = snapshot.state, snapshot.version, snapshot.latest_version
        button_key = f"update.action.{UPDATE_BUTTON_ACTION_MAP.get(state, 'check')}"
        content_key = f"update.state.{state}"
        intermediate = is_intermediate(version, latest_version)
        if intermediate and state in ACTIONABLE_UPDATE_STATES:
            content_key = f"update.intermediate.{state}"
        self.update_card.button.setText(tr(button_key, version=version))
        self.update_card.contentLabel.setText(tr(content_key, version=version, latest=latest_version, percent=0))
        is_downloading = state == "downloading"
        self._download_content = (content_key, version, latest_version) if is_downloading else None
        self.update_progress_bar.setVisible(is_downloading)
        if is_downloading:
            self.update_progress_bar.setValue(0)
        self.update_card.button.setEnabled(state not in {"checking", "downloading", "applying"})
        self._set_release_notes(state, version, snapshot.release_notes)

    def set_update_progress(self, downloaded: int, total: int) -> None:
        if self._download_content is None:
            return
        key, version, latest = self._download_content
        percent = download_percent(downloaded, total)
        self.update_card.contentLabel.setText(tr(key, version=version, latest=latest, percent=percent))
        self.update_progress_bar.show()
        self.update_progress_bar.setValue(percent)
