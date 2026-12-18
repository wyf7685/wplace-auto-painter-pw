import contextlib
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import LiteralString, override

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, FluentIcon, TransparentPushButton, isDarkTheme, qconfig
lazy import anyio
lazy from bot7685_ext.wplace import template_dimensions, template_thumbnail_rgba

from app.i18n import tr
lazy from app.template_store import read_image

type Area = tuple[int, int, int, int]

_MAX_PREVIEW_HEIGHT = 200
_PREVIEW_DEBOUNCE_MS = 150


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
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        self.toggle = TransparentPushButton(FluentIcon.CHEVRON_RIGHT_MED, "", self)
        self.toggle.setCheckable(True)
        self.toggle.toggled.connect(self._toggle)
        header.addWidget(self.toggle)
        header.addStretch(1)
        layout.addLayout(header)

        self._well = QFrame(self)
        self._well.setObjectName("templatePreviewWell")
        well_layout = QVBoxLayout(self._well)
        well_layout.setContentsMargins(10, 10, 10, 10)
        self.image = BodyLabel(self._well)
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setTextFormat(Qt.TextFormat.PlainText)
        self.image.setWordWrap(True)
        self.image.setMaximumHeight(_MAX_PREVIEW_HEIGHT)
        well_layout.addWidget(self.image)
        layout.addWidget(self._well)

        self._generation = 0
        self._running = False
        self._pending = False
        self._path: Path | None = None
        self._area: Area | None = None
        self._error: Callable[[], str] | None = None
        self._message: Callable[[], str] | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._load)

        qconfig.themeChanged.connect(self._apply_well_style)
        self.destroyed.connect(self._disconnect_theme)
        self._apply_well_style()
        self.toggle.setChecked(True)

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._apply_well_style)

    def _apply_well_style(self, *_args: object) -> None:
        dark = isDarkTheme()
        bg = "rgba(255, 255, 255, 0.03)" if dark else "rgba(0, 0, 0, 0.022)"
        border = "rgba(255, 255, 255, 0.08)" if dark else "rgba(0, 0, 0, 0.07)"
        self._well.setStyleSheet(
            f"QFrame#templatePreviewWell {{ background: {bg}; border: 1px solid {border}; border-radius: 8px; }}"
        )

    def retranslate(self) -> None:
        key = "config.template_preview.collapse" if self.toggle.isChecked() else "config.template_preview.expand"
        self.toggle.setText(tr(key))
        if self._message is not None:
            self.image.setText(self._message())

    def set_source(self, path: Path | None, area: Area | None, error: Callable[[], str] | None = None) -> None:
        self._path = path
        self._area = area
        self._error = error
        self._refresh()

    def _toggle(self, expanded: bool) -> None:
        self.toggle.setIcon(FluentIcon.CHEVRON_DOWN_MED if expanded else FluentIcon.CHEVRON_RIGHT_MED)
        self._well.setVisible(expanded)
        self.image.setVisible(expanded)
        self._refresh()

    def _refresh(self) -> None:
        self._generation += 1
        self._timer.stop()
        self._pending = False
        self.image.clear()
        self.image.setMinimumHeight(0)
        if not self.toggle.isChecked():
            self._message = None
        elif self._error or self._path is None:
            self._message = self._error or partial(tr, "config.template_preview.empty")
        else:
            # Keep lower fields in view when a preview finishes after error navigation.
            self.image.setMinimumHeight(_MAX_PREVIEW_HEIGHT)
            self._message = partial(tr, "config.template_preview.loading")
            self._timer.start(_PREVIEW_DEBOUNCE_MS)
        self.retranslate()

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
            self._message = partial(tr, error_key)
            self.image.setText(self._message())
        else:
            self._message = None
            # A wrapping label can otherwise collapse to zero height in the scroll form.
            self.image.setMinimumHeight(image.height())
            self.image.setPixmap(QPixmap.fromImage(image))
