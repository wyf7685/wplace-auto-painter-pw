from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QWidget
from qfluentwidgets import (
    FluentIcon,
    PushButton,
    SubtitleLabel,
    TransparentPushButton,
)

from app.i18n import TranslatableEnum, tr

from ...signals import TypedSignal
from ...theme import ThemeContext, bind_theme, colors
from ...widgets import StatusPill
from ..sections import Section


class EditorStatus(TranslatableEnum, tr_prefix="config.status"):
    SAVED = "saved"
    MODIFIED = "modified"
    SAVING = "saving"
    SAVED_INVALID = "saved_invalid"
    MODIFIED_INVALID = "modified_invalid"


_STATUS_PILL_TONES: dict[EditorStatus, colors.SemanticTone] = {
    EditorStatus.SAVED: "neutral",
    EditorStatus.MODIFIED: "warning",
    EditorStatus.SAVING: "info",
    EditorStatus.SAVED_INVALID: "error",
    EditorStatus.MODIFIED_INVALID: "error",
}


class EditorHeader(QWidget):
    """Top toolbar with page title, status pill, and per-section save/reload actions."""

    save_requested = TypedSignal[Section]()
    reload_requested = TypedSignal[Section]()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(2, 0, 2, 0)
        layout.setSpacing(8)

        self.title_label = SubtitleLabel(self)

        self._status_pill = StatusPill(self)
        self.status_label = self._status_pill.label

        layout.addWidget(self.title_label, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addSpacing(4)
        layout.addWidget(self._status_pill, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch(1)

        self.save_global_button = PushButton(FluentIcon.SAVE, "", self)
        self.reload_global_button = TransparentPushButton(FluentIcon.SYNC, "", self)
        self._header_divider = QFrame(self)
        self._header_divider.setObjectName("configHeaderDivider")
        self._header_divider.setFixedSize(1, 18)
        self.save_users_button = PushButton(FluentIcon.SAVE, "", self)
        self.reload_users_button = TransparentPushButton(FluentIcon.SYNC, "", self)
        self.retranslate()

        self.save_global_button.clicked.connect(lambda: self.save_requested.emit(Section.GLOBAL))
        self.save_users_button.clicked.connect(lambda: self.save_requested.emit(Section.USERS))
        self.reload_global_button.clicked.connect(lambda: self.reload_requested.emit(Section.GLOBAL))
        self.reload_users_button.clicked.connect(lambda: self.reload_requested.emit(Section.USERS))

        layout.addWidget(self.save_global_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.reload_global_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self._header_divider, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.save_users_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.reload_users_button, alignment=Qt.AlignmentFlag.AlignVCenter)

        bind_theme(self)

    def retranslate(self) -> None:
        self.title_label.setText(tr("config.title"))
        self.save_global_button.setText(tr(Section.GLOBAL.save_tr_key()))
        self.reload_global_button.setText(tr(Section.GLOBAL.reload_tr_key()))
        self.save_users_button.setText(tr(Section.USERS.save_tr_key()))
        self.reload_users_button.setText(tr(Section.USERS.reload_tr_key()))

    def _apply_theme(self, theme: ThemeContext) -> None:
        divider_color = theme.color(colors.DIVIDER)
        self._header_divider.setStyleSheet(
            f"QFrame#configHeaderDivider {{ background-color: {divider_color}; border: none; }}"
        )

    def set_status(self, status: EditorStatus) -> None:
        self.status_label.setText(tr(status.tr_key()))
        self._status_pill.set_tone(_STATUS_PILL_TONES[status])

    def set_actions_enabled(self, *, saving: bool, global_locked: bool, users_locked: bool) -> None:
        self.save_global_button.setEnabled(not saving and not global_locked)
        self.save_users_button.setEnabled(not saving and not users_locked)
        self.reload_global_button.setEnabled(not saving)
        self.reload_users_button.setEnabled(not saving)
