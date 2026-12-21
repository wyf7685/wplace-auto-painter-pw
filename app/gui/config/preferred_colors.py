from PySide6.QtWidgets import QWidget
lazy from bot7685_ext.wplace.consts import ALL_COLORS, ColorName
lazy from PySide6.QtCore import QRectF, Qt
lazy from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
lazy from PySide6.QtWidgets import QAbstractItemView, QHBoxLayout, QListWidgetItem, QVBoxLayout
lazy from qfluentwidgets import (
    CaptionLabel,
    FluentIcon,
    LineEdit,
    ListWidget,
    PushButton,
    SimpleCardWidget,
    StrongBodyLabel,
)

from app.i18n import tr

lazy from .. import colors
lazy from ..theme import set_label_color


class PreferredColorsEditor(QWidget):
    """Fluent editor for preferred colors based on ALL_COLORS mapping."""

    def __init__(self) -> None:
        super().__init__()
        self._color_map: dict[ColorName, tuple[int, int, int]] = dict(ALL_COLORS)

        self._hint_label = CaptionLabel(tr("preferred.hint"))
        set_label_color(self._hint_label, colors.TEXT_MUTED)
        self._filter_edit = LineEdit()
        self._filter_edit.setClearButtonEnabled(True)
        self._filter_edit.setPlaceholderText(tr("preferred.filter.placeholder"))
        self._filter_edit.textChanged.connect(self._refresh_available_list)

        self._available_list = ListWidget()
        self._available_list.setMinimumHeight(210)
        self._available_list.setSelectionMode(ListWidget.SelectionMode.SingleSelection)
        self._available_list.itemDoubleClicked.connect(self._on_add_clicked)

        self._selected_list = ListWidget()
        self._selected_list.setMinimumHeight(210)
        self._selected_list.setSelectionMode(ListWidget.SelectionMode.SingleSelection)
        self._selected_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self._selected_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._selected_list.itemDoubleClicked.connect(self._on_remove_clicked)

        self._add_btn = PushButton(FluentIcon.RIGHT_ARROW, tr("preferred.add"))
        self._add_btn.clicked.connect(self._on_add_clicked)
        self._remove_btn = PushButton(FluentIcon.LEFT_ARROW, tr("preferred.remove"))
        self._remove_btn.clicked.connect(self._on_remove_clicked)
        self._clear_btn = PushButton(FluentIcon.DELETE, tr("preferred.clear"))
        self._clear_btn.clicked.connect(self._on_clear_clicked)

        left_card = SimpleCardWidget(self)
        left_layout = QVBoxLayout(left_card)
        left_layout.setContentsMargins(12, 12, 12, 12)
        left_layout.setSpacing(8)
        left_layout.addWidget(StrongBodyLabel(tr("preferred.available"), left_card))
        left_layout.addWidget(self._filter_edit)
        left_layout.addWidget(self._available_list, 1)

        right_card = SimpleCardWidget(self)
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(12, 12, 12, 12)
        right_layout.setSpacing(8)
        right_layout.addWidget(StrongBodyLabel(tr("preferred.priority"), right_card))
        right_layout.addWidget(self._selected_list, 1)

        ops_layout = QVBoxLayout()
        ops_layout.setSpacing(8)
        ops_layout.addStretch(1)
        ops_layout.addWidget(self._add_btn)
        ops_layout.addWidget(self._remove_btn)
        ops_layout.addSpacing(4)
        ops_layout.addWidget(self._clear_btn)
        ops_layout.addStretch(1)

        list_row = QHBoxLayout()
        list_row.setSpacing(12)
        list_row.addWidget(left_card, stretch=1)
        list_row.addLayout(ops_layout)
        list_row.addWidget(right_card, stretch=1)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)
        root.addWidget(self._hint_label)
        root.addLayout(list_row)
        self._refresh_available_list()

    @staticmethod
    def _hex_of(rgb: tuple[int, int, int]) -> str:
        return f"#{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}"

    @staticmethod
    def _swatch_icon(rgb: tuple[int, int, int]) -> QIcon:
        pixmap = QPixmap(16, 16)
        pixmap.fill(Qt.GlobalColor.transparent)
        with QPainter(pixmap) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(1.0, 1.0, 14.0, 14.0)
            painter.setPen(QPen(QColor(128, 128, 128, 145), 1.0))
            painter.setBrush(QColor(*rgb))
            painter.drawRoundedRect(rect, 3.5, 3.5)
        return QIcon(pixmap)

    def _make_item(self, name: str) -> QListWidgetItem:
        assert name in self._color_map, f"Color name '{name}' not found in color map"
        rgb = self._color_map[name]
        item = QListWidgetItem(f"{name}  {self._hex_of(rgb)}")
        item.setData(Qt.ItemDataRole.UserRole, name)
        item.setToolTip(tr("preferred.rgb_tooltip", r=rgb[0], g=rgb[1], b=rgb[2]))
        item.setIcon(self._swatch_icon(rgb))
        return item

    def set_colors(self, colors: list[str]) -> None:
        self._selected_list.clear()
        unique = dict.fromkeys(str(color).strip() for color in colors)
        for value in unique:
            if value and value in self._color_map:
                self._selected_list.addItem(self._make_item(value))
        self._refresh_available_list()

    def colors(self) -> list[str]:
        names = (
            str(raw).strip()
            for idx in range(self._selected_list.count())
            if (raw := self._selected_list.item(idx).data(Qt.ItemDataRole.UserRole)) is not None
        )
        return [name for name in dict.fromkeys(names) if name]

    def _refresh_available_list(self) -> None:
        query = self._filter_edit.text().strip().lower()
        selected = set(self.colors())
        self._available_list.clear()
        for name, rgb in self._color_map.items():
            if name in selected:
                continue
            if query and query not in name.lower() and query not in self._hex_of(rgb).lower():
                continue
            self._available_list.addItem(self._make_item(name))

    def _on_add_clicked(self) -> None:
        if (item := self._available_list.currentItem()) is None:
            return
        raw = item.data(Qt.ItemDataRole.UserRole)
        name = str(raw).strip() if raw is not None else ""
        if not name or name in set(self.colors()):
            return
        self._selected_list.addItem(self._make_item(name))
        self._selected_list.setCurrentRow(self._selected_list.count() - 1)
        self._refresh_available_list()

    def _on_remove_clicked(self) -> None:
        row = self._selected_list.currentRow()
        if row < 0:
            return
        self._selected_list.takeItem(row)
        if self._selected_list.count() > 0:
            self._selected_list.setCurrentRow(min(row, self._selected_list.count() - 1))
        self._refresh_available_list()

    def _on_clear_clicked(self) -> None:
        if self._selected_list.count() > 0:
            self._selected_list.clear()
            self._refresh_available_list()
