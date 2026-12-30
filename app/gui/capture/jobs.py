from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import override

from PySide6.QtCore import QBuffer, QIODevice, QObject, QRunnable, QSaveFile
from PySide6.QtGui import QImage, QImageWriter
lazy import anyio
lazy import anyio.to_thread

from app.config import UnplacedTemplateError, load_shared_template
from app.i18n import LocalizedText, tr_lazy
from app.log import logger
from app.wplace.capture import TileRange, load_tiles

from ..config.template import Area
from ..signals import TypedSignal
from .pending import PendingImage
from .region import Frame


@dataclass(frozen=True, slots=True)
class MapLoad:
    bounds: TileRange
    cached: dict[tuple[int, int], bytes] | None

    async def load(self, stop: Event) -> Frame | None:
        async def watch() -> None:
            await anyio.to_thread.run_sync(stop.wait, abandon_on_cancel=True)
            group.cancel_scope.cancel()

        async with anyio.create_task_group() as group:
            group.start_soon(watch)
            tiles, data = await load_tiles(self.bounds, self.cached)
            group.cancel_scope.cancel()
        if stop.is_set():
            return None
        image = QImage.fromData(data)
        if (image.width(), image.height()) != self.bounds.size:
            raise ValueError("Invalid map image dimensions")
        return Frame(image, self.bounds.origin, bounds=self.bounds, tiles=tiles)


@dataclass(frozen=True, slots=True)
class Export:
    frame: Frame
    area: Area
    target: Path
    pending: PendingImage | None = None

    def write(self) -> LocalizedText | None:
        image = self.frame.image.copy(*self.area)
        if image.isNull():
            raise OSError("Cannot allocate crop")
        if self.pending is not None and image.hasAlphaChannel():
            rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
            if not any(rgba.constBits()[3::4]):
                return tr_lazy("capture.transparent")
        device = QBuffer() if self.pending is not None else QSaveFile(str(self.target))
        if not device.open(QIODevice.OpenModeFlag.WriteOnly):
            raise OSError(device.errorString())
        writer = QImageWriter(device, b"png")
        if not writer.write(image):
            raise OSError(writer.errorString())
        if isinstance(device, QBuffer):
            assert self.pending is not None
            self.pending.stage(self.target, bytes(device.data().data()))
        elif not device.commit():
            raise OSError(device.errorString())
        return None


class _Signals(QObject):
    finished = TypedSignal[Frame | Export | LocalizedText | None]()


class CaptureJob(QRunnable):
    def __init__(self, request: Path | MapLoad | Export) -> None:
        super().__init__()
        self.request = request
        self.signals = _Signals()
        self.stop = Event()

    @override
    def run(self) -> None:
        if self.stop.is_set():
            self.signals.finished.emit(None)
            return
        request = self.request
        try:
            if isinstance(request, Path):
                share = load_shared_template(request)
                image = QImage.fromData(share.png)
                if image.isNull():
                    raise ValueError("Invalid converted template")
                result = Frame(image, share.coords, request, share.unlocked)
            elif isinstance(request, Export):
                result = request.write() or request
            else:
                result = anyio.run(request.load, self.stop)
        except UnplacedTemplateError:
            result = tr_lazy("config.share.unplaced")
        except Exception:
            logger.exception("Cannot complete image capture: {}", type(request).__name__)
            if isinstance(request, Path):
                result = tr_lazy("config.share.invalid")
            elif isinstance(request, Export):
                result = tr_lazy("capture.write_failed")
            else:
                result = tr_lazy("capture.load_failed")
        finally:
            self.stop.set()
        self.signals.finished.emit(result)
