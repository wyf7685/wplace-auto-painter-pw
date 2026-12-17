from typing import LiteralString

from PySide6.QtWidgets import QWidget
from qfluentwidgets import BodyLabel
lazy from PySide6.QtCore import Qt
lazy from PySide6.QtWidgets import QHBoxLayout, QSizePolicy

lazy from app.i18n import lang, tr

from .button import HelpHintButton


class HelpFieldLabel(QWidget):
    """Field name and help icon share a line box and align by visible glyph bounds."""

    def __init__(
        self,
        title_key: LiteralString,
        help_key: LiteralString,
        parent: QWidget | None = None,
        *,
        min_width: int = 0,
        top_margin: int = 0,
    ) -> None:
        super().__init__(parent)
        if min_width > 0:
            self.setMinimumWidth(min_width)
        if top_margin > 0:
            self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.MinimumExpanding)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, top_margin, 0, 0)
        layout.setSpacing(6)
        alignment = Qt.AlignmentFlag.AlignTop if top_margin > 0 else Qt.AlignmentFlag.AlignVCenter
        label = BodyLabel(tr(title_key), self)
        layout.addWidget(label, alignment=alignment)
        if lang.has_translation(help_key):
            layout.addWidget(HelpHintButton(help_key, self, label=label), alignment=alignment)
        layout.addStretch(1)
