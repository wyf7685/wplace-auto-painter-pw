from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QWidget
from qfluentwidgets import BodyLabel, IconWidget, InfoBarIcon

from ..theme import ThemeContext, bind_theme, colors, set_label_color


class NoticeBanner(QFrame):
    def __init__(self, kind: colors.BannerKind, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("noticeBanner")
        self._palette = colors.BANNERS[kind]
        self._radius = 6 if kind == "neutral" else 8
        self.row = QHBoxLayout(self)
        padding = 9 if kind == "neutral" else 8
        self.row.setContentsMargins(12, padding, 12, padding)
        self.row.setSpacing(10)
        icon_type = (
            InfoBarIcon.ERROR if kind == "error" else InfoBarIcon.INFORMATION if kind == "info" else InfoBarIcon.WARNING
        )
        icon = IconWidget(icon_type, self)
        icon.setFixedSize(16, 16)
        self.label = BodyLabel(self)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        set_label_color(self.label, self._palette.fg)
        self.row.addWidget(icon, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.row.addWidget(self.label, 1)
        bind_theme(self)

    def _apply_theme(self, theme: ThemeContext) -> None:
        bg = theme.color(self._palette.bg)
        border = theme.color(self._palette.border)
        self.setStyleSheet(
            f"QFrame#noticeBanner {{ background-color: {bg}; border: 1px solid {border}; "
            f"border-radius: {self._radius}px; }}"
        )
