import sys

from PySide6.QtWidgets import QApplication, QWidget

if sys.platform == "win32":
    lazy import win32clipboard
    lazy from winerror import ERROR_ACCESS_DENIED


class ClipboardWrite:
    """One copy request. Only a busy clipboard may be retried."""

    def __init__(self, text: str) -> None:
        self.text = text
        self._sequence = (
            win32clipboard.GetClipboardSequenceNumber()
            if sys.platform == "win32" and QApplication.platformName() == "windows"
            else None
        )

    def attempt(self, owner: QWidget) -> bool | None:
        if self._sequence is None:
            clipboard = QApplication.clipboard()
            clipboard.setText(self.text)
            return clipboard.text() == self.text

        # Qt's Windows backend sleeps on the GUI thread when OleSetClipboard is busy.
        try:
            win32clipboard.OpenClipboard(int(owner.winId()))
        except win32clipboard.error as exc:
            return None if exc.winerror == ERROR_ACCESS_DENIED else False

        try:
            return self._write_open_clipboard()
        except win32clipboard.error:
            return False

    def _write_open_clipboard(self) -> bool:
        try:
            # Check under the same lock as the write so a retry cannot replace a newer copy.
            if win32clipboard.GetClipboardSequenceNumber() != self._sequence:
                return False
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(self.text, win32clipboard.CF_UNICODETEXT)
            return win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT) == self.text
        finally:
            win32clipboard.CloseClipboard()
