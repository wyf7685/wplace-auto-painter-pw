import contextlib
from pathlib import Path
from typing import override

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLabel
lazy from PySide6.QtCore import QPoint, QPointF, QRect, Qt
lazy from PySide6.QtGui import (
    QDragEnterEvent,
    QDropEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPixmap,
    QResizeEvent,
    QWheelEvent,
)
lazy from PySide6.QtWidgets import QSizePolicy, QWidget
lazy from qfluentwidgets import isDarkTheme, qconfig, themeColor

lazy from app.i18n import tr

_MIN_SCALE = 0.1
_MAX_SCALE = 8.0
_ZOOM_STEP = 1.1


class ImageDropLabel(QLabel):
    """Preview with left-drag selection, right-drag panning and wheel zoom.

    Keep selection endpoints in original image pixels: a resize, pan or zoom must never
    change the saved crop. Only user edits emit selection_changed, so loading a draft
    does not turn an untouched selection into an explicit clear.
    """

    selection_changed = Signal()
    image_changed = Signal(str)
    image_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setText(tr("image_drop.placeholder"))
        self._update_style()
        qconfig.themeChanged.connect(self._update_style)
        self.destroyed.connect(self._disconnect_theme)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(400, 300)
        self.filepath: str | None = None

        self._orig_pixmap: QPixmap | None = None
        self._display_pixmap: QPixmap | None = None
        self._scale = 1.0
        self._offset_x = 0
        self._offset_y = 0

        self._panning = False
        self._pan_last_pos: QPoint | None = None
        self._sel_start: QPointF | None = None
        self._sel_end: QPointF | None = None
        self._is_drawing = False

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._update_style)

    def _update_style(self, *_args: object) -> None:
        dark = isDarkTheme()
        border_color = "rgba(255, 255, 255, 0.24)" if dark else "rgba(0, 0, 0, 0.18)"
        text_color = "#9ca3af" if dark else "#57606a"
        base_bg = "rgba(255, 255, 255, 0.025)" if dark else "rgba(0, 0, 0, 0.018)"
        hover_bg = "rgba(255, 255, 255, 0.05)" if dark else "rgba(0, 0, 0, 0.035)"
        accent = themeColor().name()
        self.setStyleSheet(f"""
            ImageDropLabel {{
                border: 1.5px dashed {border_color};
                border-radius: 10px;
                padding: 12px;
                color: {text_color};
                font-size: 14px;
                background-color: {base_bg};
            }}
            ImageDropLabel:hover {{
                background-color: {hover_bg};
                border-color: {accent};
            }}
        """)

    # --- Drag & drop ---
    @override
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    @override
    def dropEvent(self, event: QDropEvent) -> None:
        urls = event.mimeData().urls()
        if not urls:
            return
        path = urls[0].toLocalFile()
        if Path(path).is_file():
            self.set_image(path)

    def set_image(self, path: str) -> None:
        pix = QPixmap(path)
        if pix.isNull():
            self.setText(tr("image_drop.invalid_image"))
            self.filepath = None
            self._orig_pixmap = None
            self._display_pixmap = None
            self.clear_selection()
            self.image_changed.emit("")
            return

        self.filepath = path
        self._orig_pixmap = pix
        self._scale = max(
            _MIN_SCALE, min(1.0, self.width() / max(1, pix.width()), self.height() / max(1, pix.height()))
        )
        self._rescale()
        self._center_offsets()
        self.setPixmap(QPixmap())
        self.clear_selection()
        self.image_changed.emit(path)

    def _rescale(self) -> None:
        """Rebuild the display pixmap only when the image or scale changes."""
        if (orig := self._orig_pixmap) is None:
            self._display_pixmap = None
            return
        self._display_pixmap = orig.scaled(
            max(1, round(orig.width() * self._scale)),
            max(1, round(orig.height() * self._scale)),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )

    def _display_size(self) -> tuple[int, int]:
        if (disp := self._display_pixmap) is None:
            return (0, 0)
        return (disp.width(), disp.height())

    @staticmethod
    def _clamp_offset(offset: int, extent: int, label_extent: int) -> int:
        """Center small images; clamp larger ones to avoid exposing empty space."""
        if extent <= label_extent:
            return (label_extent - extent) // 2
        return max(label_extent - extent, min(offset, 0))

    def _center_offsets(self) -> None:
        disp_w, disp_h = self._display_size()
        self._offset_x = self._clamp_offset(0, disp_w, self.width())
        self._offset_y = self._clamp_offset(0, disp_h, self.height())

    def _clamp_offsets(self) -> None:
        disp_w, disp_h = self._display_size()
        self._offset_x = self._clamp_offset(self._offset_x, disp_w, self.width())
        self._offset_y = self._clamp_offset(self._offset_y, disp_h, self.height())

    def _to_origin(self, point: QPoint) -> QPointF | None:
        """Map widget coordinates to the original image, including its exclusive right/bottom edges."""
        if (orig := self._orig_pixmap) is None or self._scale <= 0:
            return None
        x = (point.x() - self._offset_x) / self._scale
        y = (point.y() - self._offset_y) / self._scale
        return QPointF(max(0.0, min(float(orig.width()), x)), max(0.0, min(float(orig.height()), y)))

    def _to_display(self, point: QPointF) -> QPoint:
        return QPoint(round(point.x() * self._scale) + self._offset_x, round(point.y() * self._scale) + self._offset_y)

    def has_selection(self) -> bool:
        return self._sel_start is not None and self._sel_end is not None

    def clear_selection(self) -> None:
        self._sel_start = None
        self._sel_end = None
        self._is_drawing = False
        self.update()

    def get_selection_display_rect(self) -> QRect | None:
        if self._sel_start is None or self._sel_end is None:
            return None
        p1 = self._to_display(self._sel_start)
        p2 = self._to_display(self._sel_end)
        x1, x2 = sorted((p1.x(), p2.x()))
        y1, y2 = sorted((p1.y(), p2.y()))
        return QRect(x1, y1, x2 - x1, y2 - y1)

    def get_selection_origin_rect(self) -> QRect | None:
        if (orig := self._orig_pixmap) is None or self._sel_start is None or self._sel_end is None:
            return None
        x1, x2 = sorted((self._sel_start.x(), self._sel_end.x()))
        y1, y2 = sorted((self._sel_start.y(), self._sel_end.y()))
        left = max(0, min(orig.width() - 1, int(x1)))
        top = max(0, min(orig.height() - 1, int(y1)))
        right = max(left + 1, min(orig.width(), round(x2)))
        bottom = max(top + 1, min(orig.height(), round(y2)))
        return QRect(left, top, right - left, bottom - top)

    def set_selection_from_original_rect(self, rect: QRect) -> None:
        if self._orig_pixmap is None:
            return
        self._sel_start = QPointF(rect.x(), rect.y())
        self._sel_end = QPointF(rect.x() + rect.width(), rect.y() + rect.height())
        self.update()

    def selection_rect(self) -> tuple[int, int, int, int] | None:
        if self.filepath is None or (rect := self.get_selection_origin_rect()) is None:
            return None
        return (rect.x(), rect.y(), rect.width(), rect.height())

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        # Selections are stored in original pixels; only the display offsets need clamping.
        self._clamp_offsets()
        self.update()

    @override
    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._display_pixmap is None:
            if event.button() == Qt.MouseButton.LeftButton:
                self.image_requested.emit()
                event.accept()
            return

        if event.button() == Qt.MouseButton.RightButton:
            self._panning = True
            self._pan_last_pos = event.pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif event.button() == Qt.MouseButton.LeftButton:
            self._sel_start = self._sel_end = self._to_origin(event.pos())
            self._is_drawing = self._sel_start is not None
            self.update()

    @override
    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._panning and self._pan_last_pos is not None:
            delta = event.pos() - self._pan_last_pos
            self._offset_x += delta.x()
            self._offset_y += delta.y()
            self._clamp_offsets()
            self._pan_last_pos = event.pos()
            self.update()
        elif self._is_drawing:
            self._sel_end = self._to_origin(event.pos())
            self.update()

    @override
    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._is_drawing:
            self._sel_end = self._to_origin(event.pos())
            self._is_drawing = False
            self.update()
            self.selection_changed.emit()
        elif event.button() == Qt.MouseButton.RightButton and self._panning:
            self._panning = False
            self._pan_last_pos = None
            self.unsetCursor()
            self.update()

    @override
    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._orig_pixmap is None or (delta := event.angleDelta().y()) == 0:
            return

        new_scale = max(_MIN_SCALE, min(_MAX_SCALE, self._scale * (_ZOOM_STEP if delta > 0 else 1 / _ZOOM_STEP)))
        if abs(new_scale - self._scale) < 1e-6:
            return

        anchor = event.position().toPoint()
        origin_at_anchor = self._to_origin(anchor)
        self._scale = new_scale
        self._rescale()
        if origin_at_anchor is not None:
            self._offset_x = round(anchor.x() - origin_at_anchor.x() * new_scale)
            self._offset_y = round(anchor.y() - origin_at_anchor.y() * new_scale)
        self._clamp_offsets()
        self.setPixmap(QPixmap())
        self.update()

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self._display_pixmap is None:
            return

        painter = QPainter(self)
        painter.drawPixmap(self._offset_x, self._offset_y, self._display_pixmap)
        if (rect := self.get_selection_display_rect()) is not None:
            color = themeColor()
            painter.setPen(color)
            color.setAlpha(50)
            painter.setBrush(color)
            painter.drawRect(rect)
        painter.end()
