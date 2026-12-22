import contextlib
from collections.abc import Mapping, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import QFrame, QListWidgetItem, QVBoxLayout, QWidget
from qfluentwidgets import (
    CaptionLabel,
    FluentIcon,
    ListWidget,
    PrimaryPushButton,
    PushButton,
    SimpleCardWidget,
    isDarkTheme,
    qconfig,
)

from app.i18n import tr

from ..feedback import GlobalSettingsButton, UserErrorDelegate
from ..session import UserDraft


class NavigationSidebar(SimpleCardWidget):
    """Sidebar card holding the global settings entry, users list, and add/remove controls."""

    globals_selected = Signal()
    user_selected = Signal(str)
    add_user_requested = Signal()
    remove_user_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._user_keys: tuple[str, ...] = ()

        self.setMinimumWidth(205)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        self.global_button = GlobalSettingsButton()
        self.global_button.clicked.connect(self.globals_selected)
        layout.addWidget(self.global_button)

        self._nav_divider = QFrame(self)
        self._nav_divider.setObjectName("configNavDivider")
        self._nav_divider.setFixedHeight(1)
        layout.addWidget(self._nav_divider)

        self.users_section_label = CaptionLabel(self)
        self.users_section_label.setContentsMargins(6, 2, 6, 0)
        self.users_section_label.setTextColor(QColor("#6b7280"), QColor("#9ca3af"))
        section_font = self.users_section_label.font()
        section_font.setWeight(QFont.Weight.DemiBold)
        self.users_section_label.setFont(section_font)
        layout.addWidget(self.users_section_label)

        self.users_list = ListWidget(self)
        self.users_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.users_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.users_list.setItemDelegate(UserErrorDelegate(self.users_list))
        self.users_list.currentRowChanged.connect(self._on_row_changed)
        layout.addWidget(self.users_list, 1)

        self.add_user_btn = PrimaryPushButton(FluentIcon.ADD, "", self)
        self.remove_user_btn = PushButton(FluentIcon.DELETE, "", self)
        self._translate_controls()
        self.add_user_btn.clicked.connect(self.add_user_requested)
        self.remove_user_btn.clicked.connect(self.remove_user_requested)
        layout.addWidget(self.add_user_btn)
        layout.addWidget(self.remove_user_btn)

        qconfig.themeChanged.connect(self._apply_theme)
        self.destroyed.connect(self._disconnect_theme)
        self._apply_theme()

    def retranslate(self) -> None:
        self.global_button.retranslate()
        self._translate_controls()

    def _translate_controls(self) -> None:
        self.users_section_label.setText(tr("config.users.title"))
        self.add_user_btn.setText(tr("config.user.add"))
        self.remove_user_btn.setText(tr("config.user.remove"))

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._apply_theme)

    def _apply_theme(self, *_args: object) -> None:
        nav_line = "rgba(255, 255, 255, 0.08)" if isDarkTheme() else "rgba(0, 0, 0, 0.07)"
        self._nav_divider.setStyleSheet(f"QFrame#configNavDivider {{ background-color: {nav_line}; border: none; }}")

    def _on_row_changed(self, row: int) -> None:
        if 0 <= row < len(self._user_keys):
            self.user_selected.emit(self._user_keys[row])

    def refresh(
        self,
        users: Sequence[UserDraft],
        selected_key: str | None,
        error_counts: Mapping[str | None, int],
    ) -> None:
        self._user_keys = tuple(user.key for user in users)
        self.users_list.blockSignals(True)
        try:
            self.users_list.clear()
            self.global_button.set_error_count(error_counts.get(None, 0))
            self.global_button.set_selected(selected_key is None)
            for user in users:
                identifier = str(user.fields[("identifier",)] or tr("config.user.unnamed"))
                item = QListWidgetItem(identifier)
                if count := error_counts.get(user.key, 0):
                    summary = tr("config.errors.count", count=count)
                    item.setData(Qt.ItemDataRole.UserRole, count)
                    item.setToolTip(summary)
                    item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, summary)
                self.users_list.addItem(item)
            if selected_key is not None:
                for row, user in enumerate(users):
                    if user.key == selected_key:
                        self.users_list.setCurrentRow(row)
                        break
            else:
                self.users_list.setCurrentRow(-1)
        finally:
            self.users_list.blockSignals(False)

    def set_global_error_count(self, count: int) -> None:
        self.global_button.set_error_count(count)

    def set_global_selected(self, selected: bool) -> None:
        self.global_button.set_selected(selected)

    def set_sections_enabled(self, *, globals_enabled: bool, users_enabled: bool) -> None:
        self.global_button.setEnabled(globals_enabled)
        self.users_list.setEnabled(users_enabled)

    def set_mutations_enabled(self, *, can_add: bool, can_remove: bool) -> None:
        self.add_user_btn.setEnabled(can_add)
        self.remove_user_btn.setEnabled(can_remove)
