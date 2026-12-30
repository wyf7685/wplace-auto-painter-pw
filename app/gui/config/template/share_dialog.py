from pathlib import Path
from typing import override

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool
from PySide6.QtWidgets import QWidget
from qfluentwidgets import BodyLabel, MessageBoxBase

from app.config import UnplacedTemplateError, load_shared_template
from app.i18n import LocalizedText, tr, tr_lazy
from app.log import logger
from app.schemas.coords import WplacePixelCoords

from ...capture.pending import PendingImage
from ...signals import TypedSignal, slot


class _Signals(QObject):
    ready = TypedSignal[str, WplacePixelCoords, bool]()
    failed = TypedSignal[LocalizedText]()


class _Convert(QRunnable):
    def __init__(self, source: Path, directory: Path, pending: PendingImage) -> None:
        super().__init__()
        self.signals = _Signals()
        self.source = source
        self.directory = directory
        self.pending = pending

    @override
    def run(self) -> None:
        if self.pending.cancelled.is_set():
            return
        try:
            share = load_shared_template(self.source)
            if not self.pending.stage(self.directory, share.png):
                return
        except OSError:
            logger.exception("Cannot stage shared template")
            self.signals.failed.emit(tr_lazy("config.template.read_failed"))
        except UnplacedTemplateError:
            self.signals.failed.emit(tr_lazy("config.share.unplaced"))
        except ValueError:
            self.signals.failed.emit(tr_lazy("config.share.invalid"))
        except Exception:
            logger.exception("Cannot convert shared template")
            self.signals.failed.emit(tr_lazy("config.share.invalid"))
        else:
            self.signals.ready.emit(share.name, share.coords, share.unlocked)


class ShareDialog(MessageBoxBase):
    """Keep the destination draft fixed while conversion runs off the GUI thread."""

    def __init__(self, parent: QWidget, source: Path, directory: Path) -> None:
        super().__init__(parent)
        self.viewLayout.addWidget(BodyLabel(tr("config.share.loading"), self))
        self.yesButton.hide()
        self.cancelButton.setText(tr("common.cancel"))
        self.error: LocalizedText | None = None
        self.name = ""
        self.coords = ""
        self.unlocked = False
        self.display_name = str(source)
        self._pending = PendingImage()
        self.destroyed.connect(self._pending.cancel)
        task = _Convert(source, directory, self._pending)
        task.signals.ready.connect(self._ready, Qt.ConnectionType.QueuedConnection)
        task.signals.failed.connect(self._failed, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    def take_source(self) -> str | None:
        path = self._pending.take()
        return str(path) if path else None

    @override
    def done(self, code: int) -> None:
        # MessageBoxBase delays the rejected signal until the fade-out completes.
        if code == self.DialogCode.Rejected:
            self._pending.cancel()
        super().done(code)

    @slot
    def _ready(self, name: str, coords: WplacePixelCoords, unlocked: bool) -> None:
        if self._pending.cancelled.is_set():
            return
        self.name = name
        self.coords = coords.to_blue_marble_str()
        self.unlocked = unlocked
        self.accept()

    @slot
    def _failed(self, error: LocalizedText) -> None:
        if not self._pending.cancelled.is_set():
            self.error = error
            self.reject()
