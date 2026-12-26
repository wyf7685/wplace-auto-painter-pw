from collections.abc import Callable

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
    setCustomStyleSheet,
)

lazy from app.const import APP_NAME, REPOSITORY_RELEASES_URL, REPOSITORY_URL
lazy from app.i18n import tr, tr_lazy
lazy from app.version import get_commit_hash, get_version_display

lazy from ..release_notes import StyledMarkdownBrowser
lazy from ..update import (
    ACTIONABLE_UPDATE_STATES,
    UPDATE_BUTTON_ACTION_MAP,
    DownloadDetails,
    DownloadProgress,
    UpdateSnapshot,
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
        self._snapshot = UpdateSnapshot("idle")
        self._pressed_update: UpdateSnapshot | None = None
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
        self.retranslate()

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
        self.description_label = BodyLabel(card)
        text_layout.addWidget(self.description_label)

        self.build_label = CaptionLabel(card)
        self.build_label.setFont(self._fixed_font())
        text_layout.addWidget(self.build_label)
        text_layout.addStretch()

        layout.addLayout(text_layout, stretch=1)

        self.current_release_notes_button = PushButton(FluentIcon.DOCUMENT, "", card)
        self.current_release_notes_button.hide()
        self.current_release_notes_button.clicked.connect(lambda: self._request_release_notes(installed=True))
        layout.addWidget(self.current_release_notes_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        return card

    def _build_application_group(self) -> SettingCardGroup:
        group = SettingCardGroup("", self)
        # Non-empty initial content reserves two lines; SettingCard.setContent() does not adjust the fixed height.
        two_line_content = " "
        commit_hash = get_commit_hash()

        if commit_hash:
            commit_card = HyperlinkCard(
                f"{REPOSITORY_URL}/commit/{commit_hash}",
                "",
                FluentIcon.CODE,
                "",
                commit_hash,
                group,
            )
            commit_card.linkButton.setIcon(FluentIcon.LINK)
            commit_card.contentLabel.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            commit_card.contentLabel.setToolTip(commit_hash)
            commit_card.contentLabel.setFont(self._fixed_font())
        else:
            commit_card = SettingCard(FluentIcon.CODE, "", two_line_content, group)

        repository_card = HyperlinkCard(REPOSITORY_URL, "", FluentIcon.GITHUB, "", two_line_content, group)
        repository_card.linkButton.setIcon(FluentIcon.LINK)
        self.update_card = PrimaryPushSettingCard("", FluentIcon.UPDATE, "", two_line_content, group)
        # SettingCard's QSS omits #primaryButton:disabled; mirror PrimaryPushButton:disabled.
        setCustomStyleSheet(
            self.update_card,
            (
                "#primaryButton:disabled { color: rgba(255, 255, 255, 0.9); "
                "background-color: rgb(205, 205, 205); border: 1px solid rgb(205, 205, 205); }"
            ),
            (
                "#primaryButton:disabled { color: rgba(255, 255, 255, 0.43); "
                "background-color: rgb(52, 52, 52); border: 1px solid rgb(52, 52, 52); }"
            ),
        )
        # Give the progress row the space normally reserved by the card's trailing stretch.
        row = self.update_card.hBoxLayout
        row.setStretch(row.indexOf(self.update_card.button) - 1, 0)
        row.setStretchFactor(self.update_card.vBoxLayout, 1)
        self._progress_box = QWidget(self.update_card)
        progress_layout = QVBoxLayout(self._progress_box)
        progress_layout.setContentsMargins(0, 6, 0, 0)
        progress_layout.setSpacing(4)
        self.update_progress_bar = ProgressBar(self._progress_box)
        self.update_progress_bar.setRange(0, 100)
        self.update_progress_bar.setMinimumWidth(240)
        self.update_progress_bar.hide()
        progress_layout.addWidget(self.update_progress_bar)
        self.download_details = DownloadDetails(self._progress_box, font_size=11)
        progress_layout.addWidget(self.download_details)
        self._progress_box.hide()
        self.update_card.vBoxLayout.addWidget(self._progress_box)
        self._update_card_height = self.update_card.height()
        self.update_card.button.pressed.connect(self._remember_update)
        self.update_card.clicked.connect(self._activate_update)
        releases_card = HyperlinkCard(
            REPOSITORY_RELEASES_URL, "", FluentIcon.CLOUD_DOWNLOAD, "", two_line_content, group
        )
        releases_card.linkButton.setIcon(FluentIcon.LINK)
        license_card = SettingCard(FluentIcon.CERTIFICATE, "", two_line_content, group)

        self.application_group = group
        self.commit_card = commit_card
        self.repository_card = repository_card
        self.releases_card = releases_card
        self.license_card = license_card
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

        self.expand_release_notes_button = PushButton(FluentIcon.DOCUMENT, "", card)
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

    def retranslate(self) -> None:
        self._translate_header()
        self.download_details.retranslate()
        self._translate_application_group()
        self.expand_release_notes_button.setText(tr("update.release_notes.expand"))
        if not self.release_notes_card.isHidden():
            self._sync_release_notes_title()
            self.release_notes_browser.retranslate()

    def _translate_header(self) -> None:
        self.description_label.setText(tr("about.description"))
        self.build_label.setText(tr("about.build", version=get_version_display()))
        self.current_release_notes_button.setText(tr("update.release_notes.view_current"))

    def _translate_application_group(self) -> None:
        self.application_group.titleLabel.setText(tr("about.section.application"))
        self.commit_card.setTitle(tr("about.commit"))
        open_text = tr("about.open")
        if isinstance(self.commit_card, HyperlinkCard):
            self.commit_card.linkButton.setText(open_text)
        else:
            self.commit_card.setContent(tr("about.commit.unknown"))
        self.repository_card.setTitle(tr("about.repository"))
        self.repository_card.setContent(tr("about.repository.description"))
        self.repository_card.linkButton.setText(open_text)
        self.releases_card.setTitle(tr("update.releases"))
        self.releases_card.setContent(tr("about.releases.description"))
        self.releases_card.linkButton.setText(open_text)
        self.license_card.setTitle(tr("about.license"))
        self.license_card.setContent(tr("about.license.description"))
        self.update_card.setTitle(tr("update.title"))
        self._sync_update_text()

    def _sync_release_notes_title(self) -> None:
        self.release_notes_title.setText(tr("update.release_notes.title", version=self._snapshot.version))

    def _set_release_notes(self) -> None:
        snapshot = self._snapshot
        if not snapshot.version or snapshot.state not in ACTIONABLE_UPDATE_STATES:
            self.release_notes_card.hide()
            self.release_notes_browser.clear_markdown()
            return

        self._sync_release_notes_title()
        self.release_notes_browser.set_markdown(
            snapshot.release_notes,
            empty_placeholder=tr_lazy("update.release_notes.empty"),
        )
        self.release_notes_card.show()

    def _remember_update(self) -> None:
        self._pressed_update = self._snapshot

    def _activate_update(self) -> None:
        pressed, self._pressed_update = self._pressed_update, None
        if pressed is not None and pressed.state == self._snapshot.state and pressed.version == self._snapshot.version:
            self._on_update()

    def _sync_update_text(self) -> None:
        snapshot = self._snapshot
        action = "verifying" if self.download_details.verifying else UPDATE_BUTTON_ACTION_MAP[snapshot.state]
        button_key = f"update.action.{action}"
        self.update_card.button.setText(tr(button_key, version=snapshot.version))
        self._sync_update_content(self.update_progress_bar.value() if snapshot.state == "downloading" else 0)

    def _sync_update_content(self, percent: int) -> None:
        snapshot = self._snapshot
        phase = "verifying" if self.download_details.verifying else snapshot.state
        key = f"update.state.{phase}"
        if snapshot.state in ACTIONABLE_UPDATE_STATES and is_intermediate(snapshot.version, snapshot.latest_version):
            key = f"update.intermediate.{phase}"
        self.update_card.contentLabel.setText(
            tr(key, version=snapshot.version, latest=snapshot.latest_version, percent=percent)
        )

    def set_update_state(self, snapshot: UpdateSnapshot) -> None:
        self._snapshot = snapshot
        is_downloading = snapshot.state == "downloading"
        self._progress_box.setVisible(is_downloading)
        self.update_progress_bar.setVisible(is_downloading)
        self.download_details.set_progress(None)
        self.update_card.setFixedHeight(self._update_card_height + (30 if is_downloading else 0))
        self.application_group.adjustSize()
        if is_downloading:
            self.update_progress_bar.setValue(0)
        self._sync_update_text()
        self.update_card.button.setEnabled(snapshot.state not in {"checking", "downloading", "applying"})
        self._set_release_notes()

    def set_update_progress(self, progress: DownloadProgress) -> None:
        if self._snapshot.state != "downloading":
            return
        self.download_details.set_progress(progress)
        self.update_progress_bar.setValue(progress.percent)
        self._sync_update_text()
