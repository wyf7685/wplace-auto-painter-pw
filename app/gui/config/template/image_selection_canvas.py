from math import ceil, floor
from pathlib import Path
from typing import override

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFrame
lazy from PySide6.QtCore import QPointF, QRectF, Qt
lazy from PySide6.QtGui import (
    QBrush,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QResizeEvent,
    QWheelEvent,
)
lazy from PySide6.QtWidgets import QSizePolicy, QWidget
lazy from qfluentwidgets import themeColor

lazy from app.i18n import tr

from ...signals import TypedSignal
from . import Area
lazy from ...theme import ThemeContext, bind_theme, colors

_MAX_SCALE = 256.0
_ZOOM_STEP = 1.1
_HANDLE_RADIUS = 5


def _pixel_span(a: float, b: float, extent: int) -> tuple[int, int]:
    """Cover touched pixels; an exact grid line is an exclusive upper edge."""
    # Inverting fractional zoom can put a grid line just above or below an integer.
    start = max(0, min(extent - 1, floor(min(a, b) + 1e-9)))
    stop = min(extent, ceil(max(a, b) - 1e-9))
    return start, max(1, stop - start)


class ImageSelectionCanvas(QFrame):
    """Preview with left-drag selection, right-drag panning and wheel zoom.

    Keep selection endpoints in original image pixels: a resize, pan or zoom must never
    change the saved crop. Only user edits emit selection_changed, so loading a draft
    does not turn an untouched selection into an explicit clear.
    """

    selection_changed = Signal()
    selection_preview = Signal()
    view_changed = Signal()
    image_changed = TypedSignal[str]()
    image_requested = Signal()

    def __init__(self, parent: QWidget | None = None, *, capture: bool = False) -> None:
        super().__init__(parent)
        self._capture = capture
        self._placeholder = tr("capture.canvas_empty") if capture else tr("image_drop.placeholder")
        self._set_message(self._placeholder)
        self.setAcceptDrops(not capture)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        if not capture:
            self.setMinimumSize(400, 300)
        self.filepath: str | None = None
        self._image = QImage()
        self._scale = 1.0
        self._offset = QPointF()
        self._fit: Area | None = None
        self._marker: tuple[int, int] | None = None
        self._area: Area | None = None
        self._pan: QPointF | None = None
        self._drag: QPointF | None = None
        self._press_pos: QPointF | None = None
        self._initial: Area | None = None
        self._creating = False
        self._pending_new = False
        self._edges = Qt.Edge(0)
        bind_theme(self)

    def retranslate(self) -> None:
        self._placeholder = tr("capture.canvas_empty") if self._capture else tr("image_drop.placeholder")
        if self._image.isNull():
            self._set_message(self._placeholder)
            self.update()

    def _set_message(self, message: str) -> None:
        self._message = message
        self.setAccessibleName(message)

    def _apply_theme(self, theme: ThemeContext) -> None:
        tile = QPixmap(20, 20)
        tile.fill(QColor(theme.choose("#eeeeee", "#404040")))
        with QPainter(tile) as painter:
            color = QColor(theme.choose("#cccccc", "#303030"))
            painter.fillRect(0, 0, 10, 10, color)
            painter.fillRect(10, 10, 10, 10, color)
        self._checker = QBrush(tile)
        text_color = theme.color(colors.TEXT_MUTED)
        base_bg = theme.choose("rgba(0, 0, 0, 0.018)", "rgba(255, 255, 255, 0.025)")
        if self._capture:
            border_color = theme.choose("rgba(0, 0, 0, 0.14)", "rgba(255, 255, 255, 0.18)")
            self.setStyleSheet(f"""
                ImageSelectionCanvas {{
                    border: 1px solid {border_color};
                    border-radius: 10px;
                    padding: 12px;
                    color: {text_color};
                    font-size: 14px;
                    background-color: {base_bg};
                }}
            """)
        else:
            border_color = theme.choose("rgba(0, 0, 0, 0.18)", "rgba(255, 255, 255, 0.24)")
            hover_bg = theme.choose("rgba(0, 0, 0, 0.035)", "rgba(255, 255, 255, 0.05)")
            self.setStyleSheet(f"""
                ImageSelectionCanvas {{
                    border: 1.5px dashed {border_color};
                    border-radius: 10px;
                    padding: 12px;
                    color: {text_color};
                    font-size: 14px;
                    background-color: {base_bg};
                }}
                ImageSelectionCanvas:hover {{
                    background-color: {hover_bg};
                    border-color: {theme.accent};
                }}
            """)

    # --- Drag & drop ---
    @override
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if not self._capture and event.mimeData().hasUrls():
            event.acceptProposedAction()

    @override
    def dropEvent(self, event: QDropEvent) -> None:
        urls = event.mimeData().urls()
        if self._capture or not urls:
            return
        path = urls[0].toLocalFile()
        if Path(path).is_file():
            self.set_image(path)

    def set_image(self, path: str) -> None:
        image = QImage(path)
        self.set_pixels(image)
        if image.isNull():
            self._set_message(tr("image_drop.invalid_image"))
        else:
            self.filepath = path
        self.image_changed.emit(self.filepath or "")

    def set_pixels(self, image: QImage) -> None:
        self.filepath = None
        self._image = image
        self._set_message(self._placeholder if image.isNull() else "")
        self._marker = None
        self._pan = None
        self.unsetCursor()
        self.set_selection(None)
        self.focus_area(None)

    def set_marker(self, point: tuple[int, int] | None) -> None:
        self._marker = point
        self.update()

    @property
    def scale(self) -> float:
        return self._scale

    def focus_area(self, area: Area | None) -> None:
        """Fit a possibly virtual source rectangle without clipping its center to the image."""
        if self._image.isNull():
            self._fit = None
            self._scale = 1.0
        else:
            self._fit = area or (0, 0, self._image.width(), self._image.height())
            x, y, w, h = self._fit
            self._scale = min(_MAX_SCALE, self.width() / w, self.height() / h)
            self._offset = QPointF(
                self.width() / 2 - (x + w / 2) * self._scale,
                self.height() / 2 - (y + h / 2) * self._scale,
            )
        self.update()
        self.view_changed.emit()

    def zoom_by(self, factor: float) -> None:
        self._zoom(factor, QPointF(self.width() / 2, self.height() / 2))

    def _zoom(self, factor: float, anchor: QPointF) -> None:
        if self._image.isNull() or self._drag is not None or self._scale == 0:
            return
        minimum = min(0.1, self._scale, self.width() / self._image.width(), self.height() / self._image.height())
        scale = max(minimum, min(_MAX_SCALE, self._scale * factor))
        if scale == self._scale:
            return
        self._fit = None
        self._offset = anchor - (anchor - self._offset) * (scale / self._scale)
        self._scale = scale
        self.update()
        self.view_changed.emit()

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._fit is not None:
            self.focus_area(self._fit)

    def _display_rect(self, area: Area) -> QRectF:
        x, y, w, h = area
        s = self._scale
        return QRectF(self._offset.x() + x * s, self._offset.y() + y * s, w * s, h * s)

    def set_selection(self, area: Area | None) -> None:
        self._drag = None
        self._press_pos = None
        self._creating = False
        self._pending_new = False
        self._area = None
        if area is not None:
            x, y, w, h = area
            right = min(x + w, self._image.width())
            bottom = min(y + h, self._image.height())
            x, y = max(0, x), max(0, y)
            if right > x and bottom > y:
                self._area = x, y, right - x, bottom - y
        self.update()

    def selection(self) -> Area | None:
        return self._area

    def _hit_test(self, pos: QPointF) -> Qt.Edge | None:
        """None creates a selection, no edges moves it, otherwise resize the hit edges."""
        if self._area is None:
            return None
        rect = self._display_rect(self._area)
        r = _HANDLE_RADIUS
        if not rect.adjusted(-r, -r, r, r).contains(pos):
            return None
        edges = Qt.Edge(0)
        # Reserve the middle of even a small selection for moving it.
        dx, dy = pos.x() - rect.center().x(), pos.y() - rect.center().y()
        if abs(dx) >= max(rect.width() / 4, rect.width() / 2 - r):
            edges |= Qt.Edge.LeftEdge if dx < 0 else Qt.Edge.RightEdge
        if abs(dy) >= max(rect.height() / 4, rect.height() / 2 - r):
            edges |= Qt.Edge.TopEdge if dy < 0 else Qt.Edge.BottomEdge
        return edges

    def _hover(self, pos: QPointF) -> None:
        edges = self._hit_test(pos)
        if edges is None:
            cursor = Qt.CursorShape.CrossCursor
        elif not edges:
            cursor = Qt.CursorShape.SizeAllCursor
        elif edges in (Qt.Edge.LeftEdge, Qt.Edge.RightEdge):
            cursor = Qt.CursorShape.SizeHorCursor
        elif edges in (Qt.Edge.TopEdge, Qt.Edge.BottomEdge):
            cursor = Qt.CursorShape.SizeVerCursor
        elif edges in (Qt.Edge.LeftEdge | Qt.Edge.TopEdge, Qt.Edge.RightEdge | Qt.Edge.BottomEdge):
            cursor = Qt.CursorShape.SizeFDiagCursor
        else:
            cursor = Qt.CursorShape.SizeBDiagCursor
        self.setCursor(cursor)

    def _move_area(self, area: Area, dx: int, dy: int) -> Area:
        x, y, w, h = area
        x = max(0, min(self._image.width() - w, x + dx))
        y = max(0, min(self._image.height() - h, y + dy))
        return x, y, w, h

    def _drag_to(self, pos: QPointF) -> None:
        if self._drag is None:
            return
        if self._pending_new:
            if self._press_pos is not None and (pos - self._press_pos).manhattanLength() < 4:
                return
            self._pending_new = False
        previous = self._area
        point = (pos - self._offset) / self._scale
        if self._creating:
            x, w = _pixel_span(self._drag.x(), point.x(), self._image.width())
            y, h = _pixel_span(self._drag.y(), point.y(), self._image.height())
            self._area = x, y, w, h
        else:
            assert self._initial is not None
            delta = point - self._drag
            dx, dy = round(delta.x()), round(delta.y())
            if not self._edges:
                self._area = self._move_area(self._initial, dx, dy)
            else:
                x, y, w, h = self._initial
                right, bottom = x + w, y + h
                if self._edges & Qt.Edge.LeftEdge:
                    x = max(0, min(right - 1, x + dx))
                if self._edges & Qt.Edge.RightEdge:
                    right = min(self._image.width(), max(x + 1, right + dx))
                if self._edges & Qt.Edge.TopEdge:
                    y = max(0, min(bottom - 1, y + dy))
                if self._edges & Qt.Edge.BottomEdge:
                    bottom = min(self._image.height(), max(y + 1, bottom + dy))
                self._area = x, y, right - x, bottom - y
        if self._area != previous:
            self.selection_preview.emit()
            self.update()

    @override
    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._image.isNull():
            if not self._capture and event.button() == Qt.MouseButton.LeftButton:
                self.image_requested.emit()
            return
        if self._drag is not None or self._pan is not None or self._scale == 0:
            return
        pos = event.position()
        if event.button() == Qt.MouseButton.RightButton:
            self._pan = pos - self._offset
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif event.button() == Qt.MouseButton.LeftButton:
            edges = self._hit_test(pos)
            point = (pos - self._offset) / self._scale
            if edges is None and not (0 <= point.x() < self._image.width() and 0 <= point.y() < self._image.height()):
                return
            self._drag = point
            self._press_pos = pos
            self._initial = self._area
            self._creating = edges is None
            # Keep an existing selection on a plain click outside it (e.g. clicking to focus).
            self._pending_new = edges is None and self._area is not None
            self._edges = edges or Qt.Edge(0)
            if not self._pending_new:
                self._drag_to(pos)

    def _pan_to(self, pos: QPointF) -> None:
        if self._pan is None:
            return
        offset = pos - self._pan
        self._fit = None
        # Keep at least one image edge reachable even after a long drag.
        self._offset = QPointF(
            max(1 - self._image.width() * self._scale, min(self.width() - 1, offset.x())),
            max(1 - self._image.height() * self._scale, min(self.height() - 1, offset.y())),
        )
        self.update()

    @override
    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._pan is not None:
            self._pan_to(event.position())
        elif self._drag is not None:
            self._drag_to(event.position())
        elif not self._image.isNull():
            self._hover(event.position())

    @override
    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag is not None:
            self._drag_to(event.position())
            self._drag = None
            self._press_pos = None
            self._creating = False
            self._pending_new = False
            self._hover(event.position())
            if self._area != self._initial:
                self.selection_changed.emit()
        elif event.button() == Qt.MouseButton.RightButton and self._pan is not None:
            self._pan_to(event.position())
            self._pan = None
            self._hover(event.position())

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if key == Qt.Key.Key_Escape and self._area is not None:
            area = None
        elif (
            key == Qt.Key.Key_A
            and event.modifiers() == Qt.KeyboardModifier.ControlModifier
            and not self._image.isNull()
        ):
            area = (0, 0, self._image.width(), self._image.height())
        elif self._area is not None and key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            step = 10 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1
            dx = (key == Qt.Key.Key_Right) - (key == Qt.Key.Key_Left)
            dy = (key == Qt.Key.Key_Down) - (key == Qt.Key.Key_Up)
            area = self._move_area(self._area, dx * step, dy * step)
        else:
            super().keyPressEvent(event)
            return
        if area != self._area:
            self.set_selection(area)
            self.selection_changed.emit()

    @override
    def wheelEvent(self, event: QWheelEvent) -> None:
        if delta := event.angleDelta().y():
            self._zoom(_ZOOM_STEP if delta > 0 else 1 / _ZOOM_STEP, event.position())

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        with QPainter(self) as painter:
            if self._image.isNull():
                painter.setPen(self.palette().windowText().color())
                flags = Qt.AlignmentFlag.AlignCenter.value | Qt.TextFlag.TextWordWrap.value
                painter.drawText(self.contentsRect(), flags, self._message)
                return

            inset = 1.5 if self._capture else 2.0
            clip_rect = QRectF(self.rect()).adjusted(inset, inset, -inset, -inset)
            if clip_rect.isEmpty():
                return
            clip = QPainterPath()
            clip.addRoundedRect(clip_rect, max(0.0, 10.0 - inset), max(0.0, 10.0 - inset))
            painter.setClipPath(clip)

            # Keep raster coordinates small and let Qt sample only the visible pixels.
            bounds = self._display_rect((0, 0, self._image.width(), self._image.height()))
            target = bounds.intersected(clip_rect)
            if target.isEmpty():
                return
            source = QRectF((target.topLeft() - self._offset) / self._scale, target.size() / self._scale)
            if self._image.hasAlphaChannel():
                painter.fillRect(target, self._checker)
            painter.drawImage(target, self._image, source)
            if self._area is not None:
                rect = self._display_rect(self._area)
                color = themeColor()
                if self._capture:
                    draw_rect = QRectF(rect)
                    if -1.0 <= draw_rect.left() < clip_rect.left() + 0.5:
                        draw_rect.setLeft(clip_rect.left() + 0.5)
                    if -1.0 <= draw_rect.top() < clip_rect.top() + 0.5:
                        draw_rect.setTop(clip_rect.top() + 0.5)
                    if clip_rect.right() - 0.5 < draw_rect.right() <= self.width() + 1.0:
                        draw_rect.setRight(clip_rect.right() - 0.5)
                    if clip_rect.bottom() - 0.5 < draw_rect.bottom() <= self.height() + 1.0:
                        draw_rect.setBottom(clip_rect.bottom() - 0.5)
                    painter.setPen(QPen(Qt.GlobalColor.white, 3))
                    painter.drawRect(draw_rect)
                    painter.setPen(QPen(color, 1))
                    painter.drawRect(draw_rect)
                    if min(rect.width(), rect.height()) >= 24:
                        painter.setBrush(Qt.GlobalColor.white)
                        visible_bounds = clip_rect.adjusted(-4, -4, 4, 4)
                        for x in (draw_rect.left(), draw_rect.center().x(), draw_rect.right()):
                            for y in (draw_rect.top(), draw_rect.center().y(), draw_rect.bottom()):
                                if (
                                    x != draw_rect.center().x() or y != draw_rect.center().y()
                                ) and visible_bounds.contains(QPointF(x, y)):
                                    hx = min(max(x, clip_rect.left() + 3.5), clip_rect.right() - 3.5)
                                    hy = min(max(y, clip_rect.top() + 3.5), clip_rect.bottom() - 3.5)
                                    painter.drawRect(QRectF(hx - 3, hy - 3, 6, 6))
                else:
                    painter.setPen(color)
                    color.setAlpha(50)
                    painter.setBrush(color)
                    painter.drawRect(rect)
            if self._marker is not None:
                x, y = self._marker
                center = self._display_rect((x, y, 1, 1)).center()
                for color, width in ((Qt.GlobalColor.black, 3), (Qt.GlobalColor.white, 1)):
                    painter.setPen(QPen(color, width))
                    for axis in (QPointF(12, 0), QPointF(0, 12)):
                        painter.drawLine(center - axis, center + axis)
