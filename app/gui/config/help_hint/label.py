from PySide6.QtWidgets import QWidget
from qfluentwidgets import BodyLabel
lazy from PySide6.QtCore import Qt
lazy from PySide6.QtWidgets import QHBoxLayout, QSizePolicy

lazy from app.i18n import LocalizedText

from .button import HelpHintButton


class HelpFieldLabel(QWidget):
    """Field name and help icon share a line box and align by visible glyph bounds."""

    def __init__(
        self,
        title: LocalizedText,
        help_text: LocalizedText,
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
        self._title = title
        self._help_text = help_text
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
        self._label.setText(self._title.resolve())
        available = self._help_text.available
        if self._hint is None:
            if available:
                self._hint = HelpHintButton(self._help_text, self, label=self._label)
                self._layout.insertWidget(1, self._hint, alignment=self._alignment)
        else:
            self._hint.setVisible(available)
            if available:
                self._hint.retranslate()
