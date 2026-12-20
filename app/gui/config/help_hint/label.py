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
        self._title_key = title_key
        self._help_key = help_key
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, top_margin, 0, 0)
        self._layout.setSpacing(6)
        self._alignment = Qt.AlignmentFlag.AlignTop if top_margin > 0 else Qt.AlignmentFlag.AlignVCenter
        self._label = BodyLabel(self)
        self._hint: HelpHintButton | None = None
        self._layout.addWidget(self._label, alignment=self._alignment)
        self._layout.addStretch(1)
        self.retranslate()

    def retranslate(self) -> None:
        self._label.setText(tr(self._title_key))
        available = lang.has_translation(self._help_key)
        if self._hint is None:
            if available:
                self._hint = HelpHintButton(self._help_key, self, label=self._label)
                self._layout.insertWidget(1, self._hint, alignment=self._alignment)
        else:
            self._hint.setVisible(available)
            if available:
                self._hint.retranslate()
