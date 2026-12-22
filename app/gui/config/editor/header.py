from typing import Literal, LiteralString

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QHBoxLayout, QWidget
from qfluentwidgets import (
    CaptionLabel,
    FluentIcon,
    PushButton,
    SubtitleLabel,
    TransparentPushButton,
)

from app.i18n import tr

from ... import colors
from ...theme import ThemeContext, bind_theme, current_theme, set_label_color

type StatusGroup = Literal["saved", "modified", "saving", "invalid"]

_STATUS_PILL_TONES: dict[StatusGroup, colors.SemanticTone] = {
    "saved": "neutral",
    "modified": "warning",
    "saving": "info",
    "invalid": "error",
}


class EditorHeader(QWidget):
    """Top toolbar with page title, status pill, and per-section save/reload actions."""

    save_requested = Signal(str)
    reload_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._status_group: StatusGroup = "saved"

        layout = QHBoxLayout(self)
        layout.setContentsMargins(2, 0, 2, 0)
        layout.setSpacing(8)

        self.title_label = SubtitleLabel(self)

        self._status_pill = QFrame(self)
        self._status_pill.setObjectName("configStatusPill")
        pill_layout = QHBoxLayout(self._status_pill)
        pill_layout.setContentsMargins(10, 3, 10, 3)
        self.status_label = CaptionLabel(self._status_pill)
        status_font = self.status_label.font()
        status_font.setWeight(QFont.Weight.DemiBold)
        self.status_label.setFont(status_font)
        pill_layout.addWidget(self.status_label, alignment=Qt.AlignmentFlag.AlignVCenter)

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
        self._apply_status_pill_style(theme)

    def _apply_status_pill_style(self, theme: ThemeContext) -> None:
        palette = colors.PILLS[_STATUS_PILL_TONES[self._status_group]]
        bg = theme.color(palette.bg)
        self._status_pill.setStyleSheet(
            f"QFrame#configStatusPill {{ background-color: {bg}; border-radius: 10px; border: none; }}"
        )
        set_label_color(self.status_label, palette.fg)

    def set_status(self, status: LiteralString, group: StatusGroup) -> None:
        self._status_group = group
        self.status_label.setText(tr("config.status." + status))
        self._apply_status_pill_style(current_theme())

    def set_actions_enabled(self, *, saving: bool, global_locked: bool, users_locked: bool) -> None:
        self.save_global_button.setEnabled(not saving and not global_locked)
        self.save_users_button.setEnabled(not saving and not users_locked)
        self.reload_global_button.setEnabled(not saving)
        self.reload_users_button.setEnabled(not saving)
