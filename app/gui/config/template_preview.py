from pathlib import Path
from typing import LiteralString, override

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, PushButton
lazy import anyio
lazy from bot7685_ext.wplace import template_dimensions, template_thumbnail_rgba

from app.i18n import tr
lazy from app.template_store import read_image

type Area = tuple[int, int, int, int]

_MAX_PREVIEW_HEIGHT = 200


async def _thumbnail(data: bytes, area: Area | None) -> QImage | None:
    width, height = template_dimensions(data)
    if area is not None:
        x, y, w, h = area
        if x >= width or y >= height:
            return None
        width, height = min(w, width - x), min(h, height - y)
        area = x, y, width, height
    scale = min(320 / width, _MAX_PREVIEW_HEIGHT / height)
    size = max(1, round(width * scale)), max(1, round(height * scale))
    pixels = await template_thumbnail_rgba(data, size, template_crop=area)
    return QImage(pixels, *size, size[0] * 4, QImage.Format.Format_RGBA8888).copy()


class _PreviewSignals(QObject):
    ready = Signal(int, object, str)


class _LoadPreview(QRunnable):
    def __init__(self, generation: int, path: Path, area: Area | None) -> None:
        super().__init__()
        self.signals = _PreviewSignals()
        self.generation = generation
        self.path = path
        self.area = area

    @override
    def run(self) -> None:
        try:
            image = anyio.run(_thumbnail, read_image(self.path), self.area)
        except OSError:
            self.signals.ready.emit(self.generation, None, "config.save.template_read_failed")
        except Exception:
            self.signals.ready.emit(self.generation, None, "config.save.template_invalid")
        else:
            self.signals.ready.emit(self.generation, image, "config.template_preview.outside")


class TemplatePreview(QWidget):
    """Only load expanded previews; discard results from superseded drafts."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.toggle = PushButton(tr("config.template_preview.expand"), self)
        self.toggle.setCheckable(True)
        self.toggle.toggled.connect(self._toggle)
        layout.addWidget(self.toggle)
        self.image = BodyLabel(self)
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setTextFormat(Qt.TextFormat.PlainText)
        self.image.setWordWrap(True)
        self.image.setMaximumHeight(_MAX_PREVIEW_HEIGHT)
        layout.addWidget(self.image)
        self._generation = 0
        self._running = False
        self._pending = False
        self._path: Path | None = None
        self._area: Area | None = None
        self._error = ""
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._load)
        self.toggle.setChecked(True)

    def set_source(self, path: Path | None, area: Area | None, error: str = "") -> None:
        self._path = path
        self._area = area
        self._error = error
        self._refresh()

    def _toggle(self, expanded: bool) -> None:
        self.toggle.setText(tr("config.template_preview.collapse" if expanded else "config.template_preview.expand"))
        self.image.setVisible(expanded)
        self._refresh()

    def _refresh(self) -> None:
        self._generation += 1
        self._timer.stop()
        self._pending = False
        self.image.clear()
        self.image.setMinimumHeight(0)
        if not self.toggle.isChecked():
            return
        if self._error or self._path is None:
            self.image.setText(self._error or tr("config.template_preview.empty"))
            return
        # Keep lower fields in view when a preview finishes after error navigation.
        self.image.setMinimumHeight(_MAX_PREVIEW_HEIGHT)
        self.image.setText(tr("config.template_preview.loading"))
        self._timer.start(150)

    def _load(self) -> None:
        if self._path is None:
            return
        if self._running:
            self._pending = True
            return
        self._running = True
        task = _LoadPreview(self._generation, self._path, self._area)
        task.signals.ready.connect(self._display, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    @Slot(int, object, str)
    def _display(self, generation: int, image: QImage | None, error_key: LiteralString) -> None:
        self._running = False
        if self._pending:
            self._pending = False
            self._load()
        if generation != self._generation:
            return
        if image is None:
            self.image.setMinimumHeight(0)
            self.image.setText(tr(error_key))
        else:
            # A wrapping label can otherwise collapse to zero height in the scroll form.
            self.image.setMinimumHeight(image.height())
            self.image.setPixmap(QPixmap.fromImage(image))
