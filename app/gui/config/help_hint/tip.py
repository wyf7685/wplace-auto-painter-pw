from typing import override

from PySide6.QtCore import QObject
from qfluentwidgets import TeachingTip, TeachingTipTailPosition, TeachingTipView
from qfluentwidgets.components.widgets.teaching_tip import BottomTailTeachingTipManager, TopTailTeachingTipManager
lazy from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt
lazy from PySide6.QtGui import QRegion
lazy from PySide6.QtWidgets import QWidget

lazy from .button import HelpHintButton

_HELP_TIP_GAP = 4
# Short tips stay at least this wide. Longer tips grow with the longest sentence.
_HELP_TEXT_MIN_WIDTH = 160


class HelpTipView(TeachingTipView):
    """Teaching tip body. Each sentence is one line; nothing else wraps."""

    def __init__(self, content: str) -> None:
        super().__init__("", content, isClosable=False, tailPosition=TeachingTipTailPosition.BOTTOM)

    def set_content(self, text: str) -> None:
        self.content = text
        self._adjustText()
        self.adjustSize()

    @override
    def _adjustText(self) -> None:
        self.titleLabel.setVisible(False)
        self.contentLabel.setVisible(True)
        self.contentLabel.setWordWrap(False)
        self.contentLabel.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.contentLabel.setText(self.content)
        lines = [line for line in self.content.splitlines() if line] or [self.content]
        metrics = self.contentLabel.fontMetrics()
        text_width = max(metrics.horizontalAdvance(line) for line in lines)
        # A few extra pixels keep the last glyph inside the label bounds.
        width = max(text_width + 4, _HELP_TEXT_MIN_WIDTH)
        self.contentLabel.setMinimumWidth(width)
        self.contentLabel.setMaximumWidth(width)


class HelpTipPositionManager(BottomTailTeachingTipManager):
    @override
    def position(self, tip: TeachingTip) -> QPoint:
        position = super()._pos(tip) - QPoint(0, _HELP_TIP_GAP)
        button_rect = QRect(tip.target.mapToGlobal(QPoint()), tip.target.size())
        target_rect = button_rect
        if isinstance(tip.target, HelpHintButton):
            target_rect = tip.target.icon_rect().translated(button_rect.topLeft()).toAlignedRect()
            position.setY(position.y() + target_rect.top() - button_rect.top())
        margins = tip.hBoxLayout.contentsMargins()
        size = tip.sizeHint()
        screen = tip.target.screen().availableGeometry()
        above = position.y() + margins.top() >= screen.top()
        if not above:
            position.setY(target_rect.bottom() + 1 + _HELP_TIP_GAP - margins.top())
        position.setX(max(screen.left(), min(position.x(), screen.right() - size.width() + 1)))

        manager_type = BottomTailTeachingTipManager if above else TopTailTeachingTipManager
        if not isinstance(tip.bubble.manager, manager_type):
            manager = manager_type()
            tip.bubble.manager = manager
            tip.view.manager = manager
            manager.doLayout(tip.bubble)
            tip.bubble.update()
        # Native mask scaling can round an edge inward at fractional DPI.
        input_exclusion = button_rect.adjusted(-1, -1, 1, 1).translated(-position)
        tip.setMask(QRegion(QRect(QPoint(), size)).subtracted(QRegion(input_exclusion)))
        return position


class HelpTip(TeachingTip):
    def __init__(self, view: TeachingTipView, target: QWidget) -> None:
        super().__init__(
            view,
            target,
            duration=-1,
            tailPosition=TeachingTipTailPosition.BOTTOM,
            parent=target.window(),
            isDeleteOnClose=True,
        )
        # Shadow repaint regions must stay inside the native window when the arrow changes sides.
        bubble_rect = self.bubble.rect()
        shadow_rect = self.shadowEffect.boundingRectFor(QRectF(bubble_rect)).toAlignedRect()
        self.hBoxLayout.setContentsMargins(
            bubble_rect.left() - shadow_rect.left(),
            bubble_rect.top() - shadow_rect.top(),
            shadow_rect.right() - bubble_rect.right(),
            shadow_rect.bottom() - bubble_rect.bottom(),
        )
        self.manager = HelpTipPositionManager()
        widget: QWidget | None = target
        while widget is not None:
            widget.installEventFilter(self)
            widget = widget.parentWidget()

    @override
    def eventFilter(self, obj: QObject, e: QEvent) -> bool:
        if e.type() in (QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.WindowStateChange):
            self.move(self.manager.position(self))
            return False
        return super().eventFilter(obj, e)
