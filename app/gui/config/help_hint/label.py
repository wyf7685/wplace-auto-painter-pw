lazy from typing import LiteralString

from PySide6.QtWidgets import QWidget
from qfluentwidgets import BodyLabel
lazy from PySide6.QtCore import Qt
lazy from PySide6.QtWidgets import QHBoxLayout

lazy from app.i18n import lang, tr

from .button import HelpHintButton


class HelpFieldLabel(QWidget):
    """Field name and help icon share a line box and align by visible glyph bounds."""

    def __init__(self, title_key: LiteralString, help_key: LiteralString, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        label = BodyLabel(tr(title_key), self)
        layout.addWidget(label, alignment=Qt.AlignmentFlag.AlignVCenter)
        if lang.has_translation(help_key):
            layout.addWidget(HelpHintButton(help_key, self, label=label), alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch(1)
