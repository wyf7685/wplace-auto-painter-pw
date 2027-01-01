from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QApplication, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CompactSpinBox,
    FluentIcon,
    PushButton,
    StrongBodyLabel,
    TransparentToolButton,
)

from app.i18n import tr

from ..config.template import Area
from ..signals import TypedSignal
from ..theme import colors, set_label_color
from .region import Frame


class SelectionPanel(QWidget):
    resized = TypedSignal[int, int]()
    copied = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        panel = QVBoxLayout(self)
        panel.setContentsMargins(0, 0, 0, 0)
        panel.setSpacing(6)
        self.heading = StrongBodyLabel(self)
        panel.addWidget(self.heading)
        self.top_left = CaptionLabel(self)
        self.bottom_right = CaptionLabel(self)
        self.start = BodyLabel(self)
        self.end = BodyLabel(self)
        self.copy_start = TransparentToolButton(FluentIcon.COPY, self)
        self.copy_end = TransparentToolButton(FluentIcon.COPY, self)
        for index, (label, value, button) in enumerate(
            (
                (self.top_left, self.start, self.copy_start),
                (self.bottom_right, self.end, self.copy_end),
            )
        ):
            if index:
                panel.addSpacing(4)
            set_label_color(label, colors.TEXT_MUTED)
            panel.addWidget(label)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            button.setFixedSize(26, 26)
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(4)
            row.addWidget(value, 1, Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter)
            panel.addLayout(row)
        panel.addSpacing(4)
        self.copy_start.clicked.connect(lambda: self._copy(self.start))
        self.copy_end.clicked.connect(lambda: self._copy(self.end))
        self.width_label = CaptionLabel(self)
        self.height_label = CaptionLabel(self)
        self.width_box = CompactSpinBox(self)
        self.height_box = CompactSpinBox(self)
        columns = QHBoxLayout()
        for label, box in ((self.width_label, self.width_box), (self.height_label, self.height_box)):
            column = QVBoxLayout()
            column.addWidget(label)
            column.addWidget(box)
            box.setKeyboardTracking(False)
            box.valueChanged.connect(self._resize)
            columns.addLayout(column)
        panel.addLayout(columns)
        self.pixels = CaptionLabel(self)
        panel.addWidget(self.pixels)
        self.select_all = PushButton(self)
        self.clear = PushButton(self)
        actions = QHBoxLayout()
        actions.addWidget(self.select_all)
        actions.addWidget(self.clear)
        panel.addLayout(actions)
        panel.addStretch(1)
        self.hint = CaptionLabel(self)
        self.hint.setWordWrap(True)
        set_label_color(self.hint, colors.TEXT_MUTED)
        panel.addWidget(self.hint)
        self.retranslate()

    def retranslate(self) -> None:
        self.heading.setText(tr("capture.selection"))
        self.top_left.setText(tr("capture.start"))
        self.bottom_right.setText(tr("capture.end"))
        copy_text = tr("capture.copy")
        for button in (self.copy_start, self.copy_end):
            button.setToolTip(copy_text)
            button.setAccessibleName(copy_text)
        self.width_label.setText(tr("capture.width"))
        self.height_label.setText(tr("capture.height"))
        self.width_box.setAccessibleName(self.width_label.text())
        self.height_box.setAccessibleName(self.height_label.text())
        self.select_all.setText(tr("capture.all"))
        self.clear.setText(tr("capture.clear"))
        self.hint.setText(tr("capture.edit_hint"))

    def _copy(self, label: BodyLabel) -> None:
        QApplication.clipboard().setText(label.text())
        self.copied.emit()

    def _resize(self) -> None:
        self.resized.emit(self.width_box.value(), self.height_box.value())

    def show_area(self, frame: Frame | None, area: Area | None) -> None:
        self.select_all.setEnabled(frame is not None)
        for button in (self.copy_start, self.copy_end, self.clear, self.width_box, self.height_box):
            button.setEnabled(area is not None)
        with QSignalBlocker(self.width_box), QSignalBlocker(self.height_box):
            if frame is None or area is None:
                self.start.setText("—")
                self.end.setText("—")
                self.pixels.setText(tr("capture.no_selection"))
                self.width_box.setRange(0, 0)
                self.height_box.setRange(0, 0)
                return
            x, y, w, h = area
            start = frame.origin.offset(x, y)
            self.start.setText(str(start.as_tuple()))
            self.end.setText(str(start.offset(w - 1, h - 1).as_tuple()))
            self.pixels.setText(tr("capture.pixels", count=f"{w * h:,}"))
            self.width_box.setRange(1, frame.image.width() - x)
            self.height_box.setRange(1, frame.image.height() - y)
            self.width_box.setValue(w)
            self.height_box.setValue(h)
