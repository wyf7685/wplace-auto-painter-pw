from pathlib import Path
from threading import Event, Lock
from typing import override
from uuid import uuid4

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool
from PySide6.QtWidgets import QWidget
from qfluentwidgets import BodyLabel, MessageBoxBase

from app.config import UnplacedTemplateError, load_shared_template
from app.i18n import LocalizedText, tr, tr_lazy
from app.log import logger
from app.schemas.coords import WplacePixelCoords

from ...signals import TypedSignal, slot


class _PendingImage:
    """Transfer a closed file from the worker to the draft, or discard it on cancellation."""

    def __init__(self) -> None:
        self.cancelled = Event()
        self._lock = Lock()
        self._path: Path | None = None

    def stage(self, directory: Path, data: bytes) -> bool:
        if self.cancelled.is_set():
            return False
        target = directory / f"{uuid4()}.png"
        stream = target.open("xb")
        try:
            with stream:
                stream.write(data)
            # Cancellation must not block on I/O or try to unlink an open Windows file.
            with self._lock:
                if not self.cancelled.is_set():
                    self._path = target
                    return True
        except OSError:
            target.unlink(missing_ok=True)
            raise
        target.unlink(missing_ok=True)
        return False

    def take(self) -> Path | None:
        with self._lock:
            path, self._path = self._path, None
            return path

    def cancel(self) -> None:
        self.cancelled.set()
        if path := self.take():
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.exception("Cannot discard cancelled template")


class _Signals(QObject):
    ready = TypedSignal[str, WplacePixelCoords, bool]()
    failed = TypedSignal[LocalizedText]()


class _Convert(QRunnable):
    def __init__(self, source: Path, directory: Path, pending: _PendingImage) -> None:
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
        self._pending = _PendingImage()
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
