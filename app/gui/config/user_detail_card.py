from pathlib import Path
from typing import cast

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog, QWidget
from qfluentwidgets import InfoBar, InfoBarPosition

from app.i18n import tr
from app.schemas.fields import FieldPath

from .area_editor_dialog import AreaEditorDialog
from .fields import USER_FIELD_GROUPS
from .form import ConfigForm


class UserDetailCard(ConfigForm):
    """User-specific actions around an otherwise declarative form."""

    def __init__(self, templates_dir: Path, parent: QWidget | None = None) -> None:
        super().__init__(USER_FIELD_GROUPS, parent)
        self._templates_dir = templates_dir
        self.action_requested.connect(self._handle_action)

    def _handle_action(self, path: FieldPath) -> None:
        if path == ("_template_source",):
            self._pick_template_source()
        elif path == ("selected_area",):
            self._open_area_editor()

    def _set_template_source(self, file_path: str) -> None:
        self.set_value(("_template_source",), file_path)
        if not str(self.value(("template", "file_id")) or "").strip():
            self.set_value(("template", "file_id"), Path(file_path).stem)

    def _pick_template_source(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self, tr("config.template_dialog.title"), "", tr("config.template_dialog.filter")
        )
        if file_path:
            self._set_template_source(file_path)

    def _open_area_editor(self) -> None:
        adapter = self.adapters[("selected_area",)]
        try:
            parsed = adapter.spec.to_config(adapter.value())
            selected_area = cast("tuple[int, int, int, int]", tuple(parsed)) if isinstance(parsed, list) else None
        except ValueError, TypeError:
            InfoBar.warning(
                title=tr("config.selected_area.title"),
                content=tr("config.validation.selected_area_format"),
                orient=Qt.Orientation.Horizontal,
                isClosable=True,
                position=InfoBarPosition.TOP_RIGHT,
                duration=5000,
                parent=self,
            )
            return

        source = str(self.value(("_template_source",)) or "").strip()
        file_id = str(self.value(("template", "file_id")) or "").strip()
        path = Path(source) if source else self._templates_dir / f"{file_id}.png"
        image_path = str(path) if path.is_file() else None
        dialog = AreaEditorDialog(self.window(), image_path=image_path, selected_area=selected_area)
        if dialog.exec() == int(dialog.DialogCode.Accepted):
            area = dialog.result_area
            self.set_value(("selected_area",), "" if area is None else ",".join(str(item) for item in area))
            if dialog.result_image_path and (source or dialog.result_image_path != image_path):
                self._set_template_source(dialog.result_image_path)
        dialog.deleteLater()
