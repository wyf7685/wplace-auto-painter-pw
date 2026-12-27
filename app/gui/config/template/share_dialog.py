from pathlib import Path
from typing import LiteralString, override
from uuid import uuid4

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import QWidget
from qfluentwidgets import BodyLabel, MessageBoxBase

from app.config import load_shared_template
from app.i18n import tr
from app.log import logger
from app.schemas.coords import WplacePixelCoords


class _Signals(QObject):
    ready = Signal(str, str, object, bool)
    failed = Signal(str)


class _Convert(QRunnable):
    def __init__(self, source: Path, directory: Path) -> None:
        super().__init__()
        self.signals = _Signals()
        self.source = source
        self.directory = directory

    @override
    def run(self) -> None:
        try:
            share = load_shared_template(self.source)
            target = self.directory / f"{uuid4()}.png"
            with target.open("xb") as stream:
                stream.write(share.png)
        except OSError:
            logger.exception("Cannot stage shared template")
            self.signals.failed.emit("config.template.read_failed")
        except ValueError:
            self.signals.failed.emit("config.share.invalid")
        except Exception:
            logger.exception("Cannot convert shared template")
            self.signals.failed.emit("config.share.invalid")
        else:
            self.signals.ready.emit(str(target), share.name, share.coords, share.unlocked)


class ShareDialog(MessageBoxBase):
    """Keep the destination draft fixed while conversion runs off the GUI thread."""

    def __init__(self, parent: QWidget, source: Path, directory: Path) -> None:
        super().__init__(parent)
        self.viewLayout.addWidget(BodyLabel(tr("config.share.loading"), self))
        self.yesButton.hide()
        self.cancelButton.setText(tr("common.cancel"))
        self.error: LiteralString | None = None
        self.source = ""
        self.name = ""
        self.coords = ""
        self.unlocked = False
        task = _Convert(source, directory)
        task.signals.ready.connect(self._ready, Qt.ConnectionType.QueuedConnection)
        task.signals.failed.connect(self._failed, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    @Slot(str, str, object, bool)
    def _ready(self, source: str, name: str, coords: WplacePixelCoords, unlocked: bool) -> None:
        self.source = source
        self.name = name
        self.coords = coords.to_blue_marble_str()
        self.unlocked = unlocked
        self.accept()

    @Slot(str)
    def _failed(self, key: LiteralString) -> None:
        self.error = key
        self.reject()
