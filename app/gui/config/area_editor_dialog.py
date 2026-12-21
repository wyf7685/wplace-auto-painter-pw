from pathlib import Path
from typing import LiteralString

from qfluentwidgets import MessageBoxBase
lazy from PySide6.QtCore import QRect, Qt
lazy from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QWidget
lazy from qfluentwidgets import CaptionLabel, FluentIcon, InfoBar, InfoBarPosition, PushButton, SubtitleLabel

lazy from app.i18n import tr

lazy from .. import colors
lazy from ..dialogs import configure_dialog_footer
lazy from ..theme import set_label_color
lazy from .help_hint import HelpHintButton
lazy from .image_drop_label import ImageDropLabel


def _button_with_help(button: PushButton, help_key: LiteralString, parent: QWidget) -> QHBoxLayout:
    group = QHBoxLayout()
    group.setContentsMargins(0, 0, 0, 0)
    group.setSpacing(5)
    group.addWidget(button, alignment=Qt.AlignmentFlag.AlignVCenter)
    group.addWidget(HelpHintButton(help_key, parent), alignment=Qt.AlignmentFlag.AlignVCenter)
    return group


class AreaEditorDialog(MessageBoxBase):
    """Modal dialog for editing selected_area with ImageDropLabel."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        image_path: str | None,
        selected_area: tuple[int, int, int, int] | None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("area_editor.title"))
        self.widget.setMinimumWidth(820)
        self.viewLayout.setSpacing(12)

        self._result_area: tuple[int, int, int, int] | None = selected_area
        self._result_image_path: str | None = image_path
        self._area_dirty = False
        self._loading_initial_image = True

        title = SubtitleLabel(tr("area_editor.title"), self)
        hint = CaptionLabel(tr("area_editor.hint"), self)
        set_label_color(hint, colors.TEXT_MUTED)

        self._image_label = ImageDropLabel()
        self._image_label.selection_changed.connect(self._on_selection_changed)
        self._image_label.image_changed.connect(self._on_image_changed)
        self._image_label.image_requested.connect(self._pick_image)

        browse_btn = PushButton(FluentIcon.FOLDER, tr("area_editor.browse"))
        browse_btn.clicked.connect(self._pick_image)

        sync_btn = PushButton(FluentIcon.ACCEPT, tr("area_editor.use_current_selection"))
        sync_btn.clicked.connect(self._sync_selection)

        clear_btn = PushButton(FluentIcon.CLEAR_SELECTION, tr("area_editor.clear_selection"))
        clear_btn.clicked.connect(self._clear_selection)

        tools = QHBoxLayout()
        tools.setContentsMargins(0, 2, 0, 2)
        tools.setSpacing(12)
        tools.addWidget(hint, alignment=Qt.AlignmentFlag.AlignVCenter)
        tools.addStretch(1)
        tools.addWidget(browse_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
        tools.addLayout(_button_with_help(sync_btn, "area_editor.help.use_current_selection", self))
        tools.addLayout(_button_with_help(clear_btn, "area_editor.help.clear_selection", self))

        self.viewLayout.addWidget(title)
        self.viewLayout.addLayout(tools)
        self.viewLayout.addWidget(self._image_label, 1)

        self.yesButton.setText(tr("area_editor.ok"))
        self.cancelButton.setText(tr("area_editor.cancel"))
        configure_dialog_footer(self)

        if image_path and Path(image_path).is_file():
            self._image_label.set_image(image_path)
            if self._image_label.filepath is not None and selected_area is not None:
                self._image_label.set_selection_from_original_rect(QRect(*selected_area))
        if self._image_label.filepath is None:
            self._result_image_path = None
            self._result_area = None
        self._loading_initial_image = False

    @property
    def result_area(self) -> tuple[int, int, int, int] | None:
        return self._result_area

    @property
    def result_image_path(self) -> str | None:
        return self._result_image_path

    def _pick_image(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            tr("area_editor.select_template_image"),
            "",
            tr("area_editor.image_filter"),
        )
        if not file_path:
            return
        self._image_label.set_image(file_path)

    def _on_image_changed(self, file_path: str) -> None:
        if self._loading_initial_image:
            return
        self._result_image_path = file_path or None
        self._result_area = None
        self._area_dirty = True

    def _on_selection_changed(self) -> None:
        self._area_dirty = True

    def _sync_selection(self) -> None:
        self._result_area = self._image_label.selection_rect()
        self._area_dirty = True

    def _clear_selection(self) -> None:
        self._result_area = None
        self._image_label.clear_selection()
        self._area_dirty = True

    def validate(self) -> bool:
        if self._image_label.filepath:
            self._result_image_path = self._image_label.filepath
            if self._area_dirty:
                self._result_area = self._image_label.selection_rect()

        if not self._result_image_path or not Path(self._result_image_path).is_file():
            InfoBar.warning(
                title=tr("area_editor.warning.title"),
                content=tr("area_editor.warning.choose_image"),
                orient=Qt.Orientation.Horizontal,
                isClosable=True,
                position=InfoBarPosition.TOP,
                duration=3000,
                parent=self,
            )
            return False

        return True
