from pathlib import Path
from typing import override

from PySide6.QtCore import QEvent, QObject, Qt, QThreadPool, QTimer
from PySide6.QtGui import QImage, QResizeEvent
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import (
    CaptionLabel,
    IndeterminateProgressRing,
    MessageBoxBase,
    PrimaryPushButton,
    PushButton,
    SegmentedWidget,
    SubtitleLabel,
    TransparentPushButton,
)

from app.i18n import LocalizedText, tr, tr_lazy
from app.schemas.coords import WplacePixelCoords
from app.wplace.capture import MAX_SIDE, MAX_TILES, RADIUS, CaptureTooLarge, TileRange

from ..config.template import Area
from ..config.template.image_selection_canvas import ImageSelectionCanvas
from ..signals import slot
from ..theme import colors, set_label_color
from ..widgets import ConfirmDialog, configure_dialog_footer
from .clipboard import ClipboardWrite
from .jobs import CaptureJob, Export, MapLoad
from .pending import PendingImage
from .positions import PositionInput
from .region import Frame, Locations
from .selection import SelectionPanel


class _ElidedCaptionLabel(CaptionLabel):
    """Single-line muted label that middle-elides instead of clipping mid-character."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = ""
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(text)
        self._apply_elision()

    def _apply_elision(self) -> None:
        width = self.contentsRect().width()
        if width <= 0 or not self._full_text:
            super().setText(self._full_text)
        else:
            super().setText(self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideMiddle, width))

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._apply_elision()


class CaptureDialog(MessageBoxBase):
    """One modal capture session; only explicit template acceptance transfers a staged file."""

    def __init__(self, parent: QWidget, directory: Path | None = None) -> None:
        super().__init__(parent)
        self._directory = directory
        self._pending = PendingImage()
        self.destroyed.connect(self._pending.cancel)
        self.name = self.coords = self.display_name = ""
        self.unlocked = False
        self.frame: Frame | None = None
        self._marker: WplacePixelCoords | None = None
        self._requested: Locations | None = None
        self._job: CaptureJob | None = None
        self._closing = False
        self._message: LocalizedText | None = None
        self._sync_size()
        self.viewLayout.setContentsMargins(20, 16, 20, 12)
        self.viewLayout.setSpacing(9)
        self.buttonGroup.setMinimumHeight(64)
        self.buttonGroup.setMaximumHeight(16_777_215)
        self.buttonGroup.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self._content = QWidget(self)
        layout = QVBoxLayout(self._content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.viewLayout.addWidget(self._content, 1)

        header = QHBoxLayout()
        self.title = SubtitleLabel(self)
        self.source = SegmentedWidget(self)
        self.source.addItem("map", tr("capture.map"))
        self.source.addItem("file", tr("capture.file"))
        self.source.setCurrentItem("map")
        self.description = _ElidedCaptionLabel(self)
        set_label_color(self.description, colors.TEXT_MUTED)
        self.browse = PushButton(self)
        self.expand = PushButton(self)
        self.refresh = PushButton(self)
        header.addWidget(self.title)
        header.addSpacing(10)
        header.addWidget(self.source)
        header.addWidget(self.description, 1)
        header.addWidget(self.browse)
        header.addWidget(self.expand)
        header.addWidget(self.refresh)
        layout.addLayout(header)
        self.positions = PositionInput(self)
        layout.addWidget(self.positions)
        middle = QHBoxLayout()
        middle.setSpacing(16)
        self.canvas = ImageSelectionCanvas(self, capture=True)
        self.panel = SelectionPanel(self)
        self.panel.setFixedWidth(244)
        middle.addWidget(self.canvas, 1)
        middle.addWidget(self.panel)
        layout.addLayout(middle, 1)

        tools = QHBoxLayout()
        self.help_label = CaptionLabel(self)
        self.help_label.setWordWrap(True)
        set_label_color(self.help_label, colors.TEXT_MUTED)
        tools.addWidget(self.help_label, 1)
        self.minus = TransparentPushButton("−", self)
        self.zoom = CaptionLabel(self)
        self.zoom.setFixedWidth(52)
        self.zoom.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.plus = TransparentPushButton("+", self)
        self.fit = TransparentPushButton(self)
        self.recenter = TransparentPushButton(self)
        for control in (self.minus, self.zoom, self.plus, self.fit, self.recenter):
            tools.addWidget(control)
        layout.addLayout(tools)

        self._status_box = QWidget(self.buttonGroup)
        status_layout = QHBoxLayout(self._status_box)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.setSpacing(8)
        self.spinner = IndeterminateProgressRing(self._status_box)
        self.spinner.setFixedSize(16, 16)
        self.spinner.setStrokeWidth(2)
        self.spinner.stop()
        self.spinner.hide()
        self.status = CaptionLabel(self._status_box)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        status_layout.addWidget(self.spinner, 0, Qt.AlignmentFlag.AlignVCenter)
        status_layout.addWidget(self.status, 1, Qt.AlignmentFlag.AlignVCenter)

        self.export: PushButton = PushButton(self) if directory is not None else PrimaryPushButton(self)
        self.export.setMinimumWidth(104)
        self.export.setAutoDefault(False)
        configure_dialog_footer(self, left_widgets=(self._status_box,))
        self.buttonLayout.setStretch(0, 1)
        self.buttonLayout.setStretch(1, 0)
        self.buttonLayout.insertWidget(
            self.buttonLayout.indexOf(self.yesButton),
            self.export,
            alignment=Qt.AlignmentFlag.AlignVCenter,
        )
        self.yesButton.setVisible(directory is not None)
        self.yesButton.setAutoDefault(False)
        self.cancelButton.setAutoDefault(False)

        self.source.currentItemChanged.connect(self._source_changed)
        self.browse.clicked.connect(self._browse)
        self.expand.clicked.connect(self._expand)
        self.refresh.clicked.connect(self._refresh)
        self.positions.requested.connect(self._apply_positions)
        self.positions.clipboard_empty.connect(lambda: self._notify(tr_lazy("capture.clipboard_empty")))
        self.canvas.selection_changed.connect(self._selection_changed)
        self.canvas.selection_preview.connect(self._selection_changed)
        self.canvas.view_changed.connect(self._view_changed)
        self.panel.resized.connect(self._resize_area)
        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.timeout.connect(self._try_copy)
        self.panel.copy_start.clicked.connect(lambda: self._copy(self.panel.start.text()))
        self.panel.copy_end.clicked.connect(lambda: self._copy(self.panel.end.text()))
        self.panel.select_all.clicked.connect(self._select_all)
        self.panel.clear.clicked.connect(lambda: self._set_selection(None))
        self.minus.clicked.connect(lambda: self.canvas.zoom_by(0.5))
        self.plus.clicked.connect(lambda: self.canvas.zoom_by(2.0))
        self.fit.clicked.connect(lambda: self.canvas.focus_area(None))
        self.recenter.clicked.connect(self._center_marker)
        self.export.clicked.connect(self._save_png)
        self.retranslate()
        self.positions.edit.setFocus()

    @property
    def _file_mode(self) -> bool:
        return self.source.currentRouteKey() == "file"

    def retranslate(self) -> None:
        self.setWindowTitle(tr("capture.title"))
        self.title.setText(self.windowTitle())
        self.source.setItemText("map", tr("capture.map"))
        self.source.setItemText("file", tr("capture.file"))
        self.browse.setText(tr("area_editor.browse"))
        self.expand.setText(tr("capture.expand"))
        self.refresh.setText(tr("capture.refresh"))
        self.fit.setText(tr("capture.fit"))
        self.recenter.setText(tr("capture.recenter"))
        self.help_label.setText(tr("area_editor.hint"))
        self.export.setText(tr("capture.export"))
        self.yesButton.setText(tr("capture.use"))
        self.cancelButton.setText(tr("capture.close"))
        self.positions.retranslate()
        self.canvas.retranslate()
        self.panel.retranslate()
        self._update_controls()
        self._show_message()

    def _sync_size(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        max_w = max(320, parent.width() - 32)
        max_h = max(320, parent.height() - 32)
        width = min(1240, max_w, max(740, parent.width() - 48))
        height = min(900, max_h, max(550, parent.height() - 40))
        self.widget.setFixedSize(width, height)

    @override
    def eventFilter(self, obj: QObject, e: QEvent) -> bool:
        handled = super().eventFilter(obj, e)
        if obj is self.window() and e.type() == QEvent.Type.Resize:
            self._sync_size()
        return handled

    def _notify(self, message: LocalizedText | None = None, *, error: bool = False) -> None:
        self._message = message
        set_label_color(self.status, colors.ERROR_ACCENT if error else colors.TEXT_MUTED)
        self._show_message()

    def _show_message(self) -> None:
        text = self._message.resolve() if self._message else tr("capture.output_hint")
        self.status.setText(text)
        self.status.setToolTip(text)

    def _update_controls(self) -> None:
        frame = self.frame
        self.positions.set_source(file=self._file_mode, ready=not self._file_mode or frame is not None)
        self.browse.setVisible(self._file_mode)
        for button in (self.expand, self.refresh):
            button.setVisible(not self._file_mode)
            button.setEnabled(frame is not None)
        for control in (self.minus, self.plus, self.fit):
            control.setEnabled(frame is not None)
        self.recenter.setVisible(self._marker is not None)
        if frame:
            size = f"{frame.image.width()} × {frame.image.height()} px"
            text = f"{size} · {frame.path.name}" if frame.path else size
        else:
            text = tr("capture.open_file") if self._file_mode else ""
        self.description.set_full_text(text)
        self._selection_changed()
        self._view_changed()

    def _view_changed(self) -> None:
        set_label_color(self.zoom, colors.TEXT_PRIMARY if self.frame else colors.TEXT_MUTED)
        self.zoom.setText(f"{self.canvas.scale:.0%}" if self.frame else "—")

    def _source_changed(self) -> None:
        self.frame = None
        self._marker = None
        self.canvas.set_pixels(QImage())
        self._notify()
        self._update_controls()

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, tr("capture.open_file"), "", tr("capture.filter"))
        if path:
            self._start(Path(path))

    def _apply_positions(self) -> None:
        loc = self.positions.locations
        if loc is None:
            return
        self._notify()
        if self._file_mode:
            self._locate(loc)
            return
        try:
            bounds = TileRange.around(loc.start) if loc.single else TileRange.covering(loc.start, loc.end)
        except CaptureTooLarge:
            self._too_large()
            return
        if self.frame and self.frame.bounds and self.frame.bounds.contains(bounds):
            self._locate(loc)
        else:
            self._start(MapLoad(bounds, self.frame.tiles if self.frame else None), loc)

    def _too_large(self) -> None:
        self._notify(tr_lazy("capture.limit", tiles=MAX_TILES, side=MAX_SIDE), error=True)

    def _expand(self) -> None:
        assert self.frame
        assert self.frame.bounds
        try:
            bounds = self.frame.bounds.expanded()
        except CaptureTooLarge:
            self._too_large()
            return
        self._start(MapLoad(bounds, self.frame.tiles))

    def _refresh(self) -> None:
        assert self.frame
        assert self.frame.bounds
        self._start(MapLoad(self.frame.bounds, None))

    def _locate(self, loc: Locations) -> None:
        assert self.frame is not None
        area = loc.relative_to(self.frame.origin)
        clipped = self.frame.intersect(area)
        if clipped is None:
            self._notify(tr_lazy("capture.outside"), error=True)
            return
        if clipped != area and not ConfirmDialog.ask(
            self, tr("capture.selection"), tr("capture.clip", width=clipped[2], height=clipped[3])
        ):
            return
        self._marker = loc.start if loc.single else None
        if loc.single:
            self._set_selection(None)
            self._center_marker()
        else:
            self.canvas.set_marker(None)
            self._set_selection(clipped)
            x, y, w, h = clipped
            margin = max(1, max(w, h) // 12)
            self.canvas.focus_area((x - margin, y - margin, w + 2 * margin, h + 2 * margin))
        self.recenter.setVisible(loc.single)
        self.canvas.setFocus()

    def _marker_position(self) -> tuple[int, int]:
        assert self._marker
        assert self.frame
        x, y = self._marker.to_abs()
        left, top = self.frame.origin.to_abs()
        return x - left, y - top

    def _center_marker(self) -> None:
        x, y = self._marker_position()
        self.canvas.set_marker((x, y))
        self.canvas.focus_area((x - RADIUS, y - RADIUS, RADIUS * 2 + 1, RADIUS * 2 + 1))

    def _set_selection(self, area: Area | None) -> None:
        self.canvas.set_selection(area)
        self._selection_changed()

    def _select_all(self) -> None:
        assert self.frame
        self._set_selection((0, 0, self.frame.image.width(), self.frame.image.height()))
        self.canvas.setFocus()

    @slot
    def _resize_area(self, width: int, height: int) -> None:
        if area := self.canvas.selection():
            self._set_selection((area[0], area[1], width, height))

    def _selection_changed(self) -> None:
        area = self.canvas.selection()
        self.panel.show_area(self.frame, area)
        can_save = area is not None and self._job is None
        self.export.setEnabled(can_save)
        self.yesButton.setEnabled(can_save and self._directory is not None)

    def _copy(self, text: str) -> None:
        self._copy_timer.stop()
        self._notify()
        self._copy_request = ClipboardWrite(text)
        self._copy_delays = iter((50, 100, 150, 200))
        self._try_copy()

    def _try_copy(self) -> None:
        request = self._copy_request
        if request.text not in (self.panel.start.text(), self.panel.end.text()):
            return
        copied = request.attempt(self)
        if copied is None and (delay := next(self._copy_delays, None)) is not None:
            self._copy_timer.start(delay)
        elif copied:
            self._notify(tr_lazy("capture.copied"))
        else:
            self._notify(tr_lazy("capture.copy_failed"), error=True)

    def _save_png(self) -> None:
        area = self.canvas.selection()
        assert self.frame
        assert area
        path, _ = QFileDialog.getSaveFileName(self, tr("capture.export"), self.frame.filename(area), "PNG (*.png)")
        if path:
            self._start(Export(self.frame, area, Path(path)))

    @override
    def validate(self) -> bool:
        if self._directory is not None and self.frame and (area := self.canvas.selection()):
            self._start(Export(self.frame, area, self._directory, self._pending))
        # Acceptance waits for the staged PNG, not merely the button click.
        return False

    @property
    def _exporting(self) -> bool:
        return self._job is not None and isinstance(self._job.request, Export)

    def _start(self, request: Path | MapLoad | Export, loc: Locations | None = None) -> None:
        self._copy_timer.stop()
        job = CaptureJob(request)
        self._job = job
        self.destroyed.connect(job.stop.set)
        self._requested = loc
        self._content.setEnabled(False)
        self.export.setEnabled(False)
        self.yesButton.setEnabled(False)
        exporting = self._exporting
        self.cancelButton.setEnabled(not exporting)
        self.spinner.show()
        self.spinner.start()
        self._notify(tr_lazy("capture.saving") if exporting else tr_lazy("capture.loading"))
        job.signals.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    @slot
    def _finished(self, result: Frame | Export | LocalizedText | None) -> None:
        if self._closing:
            return
        assert self._job
        self.destroyed.disconnect(self._job.stop.set)
        self._job = None
        self.spinner.stop()
        self.spinner.hide()
        self._content.setEnabled(True)
        self.cancelButton.setEnabled(True)
        self._notify()
        if isinstance(result, LocalizedText):
            self._notify(result, error=True)
        elif isinstance(result, Frame):
            self._loaded(result)
        elif isinstance(result, Export):
            if result.pending is not None:
                x, y, _, _ = result.area
                self.display_name = result.frame.filename(result.area)
                self.name = Path(self.display_name).stem
                self.coords = result.frame.origin.offset(x, y).to_blue_marble_str()
                self.unlocked = result.frame.unlocked
                self.accept()
                return
            self._notify(tr_lazy("capture.saved"))
        self._update_controls()

    def _loaded(self, frame: Frame) -> None:
        previous, self.frame = self.frame, frame
        selection = self.canvas.selection()
        self.canvas.set_pixels(frame.image)
        if self._requested:
            self._locate(self._requested)
        elif frame.path:
            self._marker = None
            if frame.unlocked:
                self._notify(tr_lazy("config.share.unlocked"))
        elif previous:
            # Refresh and expansion keep the selection on the same world pixels.
            if selection:
                old_x, old_y = previous.origin.to_abs()
                new_x, new_y = frame.origin.to_abs()
                x, y, w, h = selection
                self._set_selection((x + old_x - new_x, y + old_y - new_y, w, h))
            if self._marker:
                self.canvas.set_marker(self._marker_position())
        self.canvas.setFocus()

    def take_source(self) -> str | None:
        path = self._pending.take()
        return str(path) if path else None

    @override
    def done(self, code: int) -> None:
        # Esc can reject the dialog even when the close button is disabled.
        if self._closing or (code == self.DialogCode.Rejected and self._exporting):
            return
        self._closing = True
        self.spinner.stop()
        self._copy_timer.stop()
        if self._job:
            self._job.stop.set()
        if code == self.DialogCode.Rejected:
            self._pending.cancel()
        super().done(code)
