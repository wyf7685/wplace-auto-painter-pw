from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import cast, override

from pydantic_core import PydanticCustomError
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog, QWidget
from qfluentwidgets import InfoBar, InfoBarPosition, LineEdit, TextEdit

from app.i18n import tr
from app.schemas.fields import FieldPath, RawValue
from app.schemas.template import TemplateConfig, validate_area_box

from .area_editor_dialog import AreaEditorDialog
from .fields import USER_FIELD_GROUPS, FieldGroup
from .form import ConfigForm
from .template_preview import Area, TemplatePreview
from .validation import area_error_message


class UserDetailCard(ConfigForm):
    """User-specific actions around an otherwise declarative form."""

    def __init__(self, templates_dir: Path, parent: QWidget | None = None) -> None:
        super().__init__(USER_FIELD_GROUPS, parent)
        self._templates_dir = templates_dir
        self._file_id = ""
        self.preview = TemplatePreview(self)
        self._group_layouts[FieldGroup.TEMPLATE].addRow(self.preview)
        self.field_changed.connect(self._preview_changed)
        self.action_requested.connect(self._handle_action)

    @override
    def retranslate(self) -> None:
        super().retranslate()
        self.preview.retranslate()

    def set_account_locked(self, locked: bool) -> None:
        for path, adapter in self.adapters.items():
            if path[0] in {"identifier", "credentials"}:
                control = cast("LineEdit | TextEdit", adapter.control)
                control.setReadOnly(locked)

    @override
    def bind(self, values: Mapping[FieldPath, RawValue]) -> None:
        raw_id = values.get(("template", "file_id"))
        self._file_id = raw_id if isinstance(raw_id, str) else ""
        super().bind(values)
        self._refresh_preview()

    def _image_path(self) -> Path | None:
        source = str(self.value(("_template_source",)) or "").strip()
        if source:
            return Path(source)
        if not self._file_id:
            return None
        try:
            file_id = TemplateConfig.validate_file_id(self._file_id)
        except ValueError:
            return None
        return self._templates_dir / f"{file_id}.png"

    def _selected_area(self) -> Area | None:
        adapter = self.adapters[("selected_area",)]
        parsed = adapter.spec.to_config(adapter.value())
        return cast("Area", tuple(parsed)) if isinstance(parsed, list) else None

    def _preview_changed(self, path: FieldPath, value: RawValue) -> None:
        if path in {("_template_source",), ("selected_area",)}:
            if path == ("_template_source",) and not str(self.value(("template", "alias")) or "").strip():
                source = str(value or "").strip()
                if source:
                    self.set_value(("template", "alias"), Path(source).stem)
            self._refresh_preview()

    def _refresh_preview(self) -> None:
        try:
            area = self._selected_area()
        except ValueError, TypeError:
            self.preview.set_source(None, None, partial(tr, "config.validation.selected_area_format"))
            return
        if area is not None:
            try:
                validate_area_box(area)
            except PydanticCustomError as error:
                self.preview.set_source(None, None, partial(area_error_message, error.type))
                return
        self.preview.set_source(self._image_path(), area)

    def _handle_action(self, path: FieldPath) -> None:
        if path == ("_template_source",):
            self._pick_template_source()
        elif path == ("selected_area",):
            self._open_area_editor()

    def _pick_template_source(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self, tr("config.template_dialog.title"), "", tr("config.template_dialog.filter")
        )
        if file_path:
            self.set_value(("_template_source",), file_path)

    def _open_area_editor(self) -> None:
        try:
            selected_area = self._selected_area()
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

        path = self._image_path()
        image_path = str(path) if path is not None and path.is_file() else None
        dialog = AreaEditorDialog(self.window(), image_path=image_path, selected_area=selected_area)
        if dialog.exec() == int(dialog.DialogCode.Accepted):
            area = dialog.result_area
            self.set_value(("selected_area",), "" if area is None else ",".join(str(item) for item in area))
            if dialog.result_image_path and dialog.result_image_path != image_path:
                self.set_value(("_template_source",), dialog.result_image_path)
        dialog.deleteLater()
