from typing import Literal

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QWidget
from qfluentwidgets import (
    FluentIcon,
    PushButton,
    SubtitleLabel,
    TransparentPushButton,
)

from app.i18n import tr

from ...signals import TypedSignal
from ...theme import ThemeContext, bind_theme, colors
from ...widgets import StatusPill
from ..persistence import Section

type EditorStatus = Literal["saved", "modified", "saving", "saved_invalid", "modified_invalid"]
type StatusGroup = Literal["saved", "modified", "saving", "invalid"]

_STATUS_PILL_TONES: dict[StatusGroup, colors.SemanticTone] = {
    "saved": "neutral",
    "modified": "warning",
    "saving": "info",
    "invalid": "error",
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

        self.save_global_button.clicked.connect(lambda: self.save_requested.emit("global"))
        self.save_users_button.clicked.connect(lambda: self.save_requested.emit("users"))
        self.reload_global_button.clicked.connect(lambda: self.reload_requested.emit("global"))
        self.reload_users_button.clicked.connect(lambda: self.reload_requested.emit("users"))

        layout.addWidget(self.save_global_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.reload_global_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self._header_divider, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.save_users_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.reload_users_button, alignment=Qt.AlignmentFlag.AlignVCenter)

        bind_theme(self)

    def retranslate(self) -> None:
        self.title_label.setText(tr("config.title"))
        self.save_global_button.setText(tr("config.save.global"))
        self.reload_global_button.setText(tr("config.reload.global"))
        self.save_users_button.setText(tr("config.save.users"))
        self.reload_users_button.setText(tr("config.reload.users"))

    def _apply_theme(self, theme: ThemeContext) -> None:
        divider_color = theme.color(colors.DIVIDER)
        self._header_divider.setStyleSheet(
            f"QFrame#configHeaderDivider {{ background-color: {divider_color}; border: none; }}"
        )

    def set_status(self, status: EditorStatus, group: StatusGroup) -> None:
        self.status_label.setText(tr(f"config.status.{status}"))
        self._status_pill.set_tone(_STATUS_PILL_TONES[group])

    def set_actions_enabled(self, *, saving: bool, global_locked: bool, users_locked: bool) -> None:
        self.save_global_button.setEnabled(not saving and not global_locked)
        self.save_users_button.setEnabled(not saving and not users_locked)
        self.reload_global_button.setEnabled(not saving)
        self.reload_users_button.setEnabled(not saving)
