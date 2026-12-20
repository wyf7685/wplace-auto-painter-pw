from collections import deque
from collections.abc import Callable

from PySide6.QtCore import Qt, Slot
from PySide6.QtGui import QFont, QFontDatabase, QTextCursor
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, CheckBox, ComboBox, FluentIcon, PushButton, TextEdit, setCustomStyleSheet

from app.i18n import tr
from app.log import logger
from app.utils.ansi_qt import LOG_BG, iter_segments

from .log_entry import LogEntry

_MAX_BLOCK_COUNT = 5000


def _monospace_font() -> QFont:
    system_fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    font = QFont(system_fixed)
    font.setFamilies(["Cascadia Mono", "Consolas", "JetBrains Mono", system_fixed.family()])
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    font.setPointSizeF(9.5)
    return font


class AnsiLogViewer(QWidget):
    """ANSI log viewer with bounded history and numeric minimum-level filtering."""

    def __init__(self, *, latest_sequence: Callable[[], int]) -> None:
        super().__init__()
        self._latest_sequence = latest_sequence
        self._last_sequence = 0
        self._entries: deque[tuple[LogEntry, int]] = deque()
        self._history_blocks = 0
        self._minimum_level = 0

        self._text = TextEdit()
        self._text.setObjectName("ansiLogTextEdit")
        self._text.setReadOnly(True)
        self._text.document().setMaximumBlockCount(_MAX_BLOCK_COUNT)
        self._text.document().setDocumentMargin(10.0)
        self._text.layer.hide()
        self._text.setFont(_monospace_font())
        self._first_line = True

        self._level_filter = ComboBox()
        self._level_filter.setMinimumWidth(120)
        self._level_filter.addItem("", userData=0)
        for name in ("TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"):
            self._level_filter.addItem(name, userData=logger.level(name).no)
        self._level_filter.currentIndexChanged.connect(self._on_level_changed)

        self._auto_scroll = CheckBox()
        self._auto_scroll.setChecked(True)
        self._minimum_label = BodyLabel()
        self._clear_btn = PushButton(FluentIcon.DELETE, "")
        self._clear_btn.clicked.connect(self.clear)
        self.retranslate()

        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(10)
        toolbar.addWidget(self._minimum_label, alignment=Qt.AlignmentFlag.AlignVCenter)
        toolbar.addWidget(self._level_filter, alignment=Qt.AlignmentFlag.AlignVCenter)
        toolbar.addSpacing(4)
        toolbar.addWidget(self._auto_scroll, alignment=Qt.AlignmentFlag.AlignVCenter)
        toolbar.addStretch(1)
        toolbar.addWidget(self._clear_btn, alignment=Qt.AlignmentFlag.AlignVCenter)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addLayout(toolbar)
        layout.addWidget(self._text, 1)

        terminal_selector = (
            "TextEdit#ansiLogTextEdit, TextEdit#ansiLogTextEdit:hover, "
            "TextEdit#ansiLogTextEdit:focus, TextEdit#ansiLogTextEdit:disabled"
        )
        setCustomStyleSheet(
            self._text,
            (
                f"{terminal_selector} {{ background-color: {LOG_BG.name()}; "
                "border: 1px solid rgba(0, 0, 0, 0.15); border-radius: 8px; padding: 2px; }"
            ),
            (
                f"{terminal_selector} {{ background-color: {LOG_BG.name()}; "
                "border: 1px solid rgba(255, 255, 255, 0.10); border-radius: 8px; padding: 2px; }"
            ),
        )
        self._text.viewport().setStyleSheet("background: transparent;")

    def retranslate(self) -> None:
        self._level_filter.setItemText(0, tr("log.all_levels"))
        self._auto_scroll.setText(tr("log.auto_scroll"))
        self._minimum_label.setText(tr("log.minimum_level"))
        self._clear_btn.setText(tr("log.clear"))

    @Slot(object)
    def append_entry(self, entry: LogEntry) -> None:
        if entry.sequence <= self._last_sequence:
            return
        self._last_sequence = entry.sequence

        # Match Qt paragraph breaks without counting CRLF twice.
        blocks = (
            entry.text.count("\n") + entry.text.count("\r") - entry.text.count("\r\n") + entry.text.count("\u2029") + 1
        )
        self._entries.append((entry, blocks))
        self._history_blocks += blocks
        # Keep the newest oversized record; the document still limits its blocks.
        while self._history_blocks > _MAX_BLOCK_COUNT and len(self._entries) > 1:
            evicted, evicted_blocks = self._entries.popleft()
            self._history_blocks -= evicted_blocks
            if evicted.level_no >= self._minimum_level:
                self._remove_oldest_blocks(evicted_blocks)

        if entry.level_no < self._minimum_level:
            return

        cursor = self._text.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.beginEditBlock()
        try:
            self._insert_text(cursor, entry.text)
        finally:
            cursor.endEditBlock()
        if self._auto_scroll.isChecked():
            self._text.moveCursor(QTextCursor.MoveOperation.End)

    def _insert_text(self, cursor: QTextCursor, text: str) -> None:
        if self._first_line:
            self._first_line = False
        else:
            cursor.insertBlock()
        for segment, fmt in iter_segments(text):
            cursor.insertText(segment, fmt)

    def _remove_oldest_blocks(self, blocks: int) -> None:
        if blocks >= self._text.document().blockCount():
            self._clear_document()
            return
        cursor = self._text.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        cursor.movePosition(QTextCursor.MoveOperation.NextBlock, QTextCursor.MoveMode.KeepAnchor, blocks)
        cursor.removeSelectedText()

    @Slot()
    def _on_level_changed(self) -> None:
        self._minimum_level = int(self._level_filter.currentData())
        self._rebuild_document()

    def _rebuild_document(self) -> None:
        scrollbar = self._text.verticalScrollBar()
        scroll_position = scrollbar.value()
        self._text.setUpdatesEnabled(False)
        self._clear_document()
        cursor = self._text.textCursor()
        cursor.beginEditBlock()
        try:
            for entry, _ in self._entries:
                if entry.level_no >= self._minimum_level:
                    self._insert_text(cursor, entry.text)
        finally:
            cursor.endEditBlock()
            self._text.setUpdatesEnabled(True)
        if self._auto_scroll.isChecked():
            self._text.moveCursor(QTextCursor.MoveOperation.End)
        else:
            scrollbar.setValue(scroll_position)

    def clear(self) -> None:
        # The bridge watermark includes events that Qt has not delivered yet.
        self._last_sequence = max(self._last_sequence, self._latest_sequence())
        self._entries.clear()
        self._history_blocks = 0
        self._clear_document()

    def _clear_document(self) -> None:
        self._text.clear()
        self._first_line = True
