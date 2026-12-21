from PySide6.QtCore import Qt
from qfluentwidgets import PushButton

from app.i18n import tr

from ...widgets import NoticeBanner


class ErrorBanner(NoticeBanner):
    def __init__(self) -> None:
        super().__init__("error")
        self.row.setContentsMargins(12, 7, 8, 7)
        self.button = PushButton(self)
        self.row.addWidget(self.button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.hide()


class RuntimeLockBanner(NoticeBanner):
    """Subtle notice bar shown while active painting locks account mutations."""

    def __init__(self) -> None:
        super().__init__("warning")
        self.retranslate()
        self.hide()

    def retranslate(self) -> None:
        self.label.setText(tr("config.runtime.account_locked"))
