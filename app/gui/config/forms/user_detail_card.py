from pathlib import Path
from typing import TYPE_CHECKING, cast, override
lazy from tempfile import TemporaryDirectory

from pydantic_core import PydanticCustomError
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog, QWidget
from qfluentwidgets import InfoBar, InfoBarPosition, LineEdit, TextEdit

from app.i18n import tr, tr_lazy
from app.log import logger
from app.schemas.fields import FieldPath, RawValue
from app.schemas.template import TemplateConfig, validate_area_box

from ..fields import USER_FIELD_GROUPS, FieldGroup
from ..session import UserDraft
from ..template import Area, AreaEditorDialog, TemplatePreview
from ..validation import area_error_message
from .adapters import SourceAdapter
from .form import ConfigForm
lazy from ...capture import CaptureDialog
lazy from ..template import ShareDialog

if TYPE_CHECKING:
    from ..editor.operations import EditorOperations


class UserDetailCard(ConfigForm):
    """User-specific actions around an otherwise declarative form."""

    def __init__(self, templates_dir: Path, operations: EditorOperations, parent: QWidget | None = None) -> None:
        super().__init__(USER_FIELD_GROUPS, parent)
        self._operations = operations
        self._templates_dir = templates_dir
        self._file_id = ""
        self._share_restore: dict[FieldPath, RawValue] = {}
        self._staging: TemporaryDirectory[str] | None = None
        self._source = cast("SourceAdapter", self.adapters[("_template_source",)])
        self._source.capture_button.clicked.connect(lambda: self._import_template())
        self.preview = TemplatePreview(self)
        self.preview.load_finished.connect(self.release_unused_images)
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

    def bind_user(self, user: UserDraft) -> None:
        raw_id = user.fields.get(("template", "file_id"))
        self._file_id = raw_id if isinstance(raw_id, str) else ""
        self._share_restore = user.share_restore
        super().bind(user.fields)
        self._refresh_preview()

    def release_unused_images(self) -> None:
        paths = self._source.original_paths
        if not paths or self._operations.worker_active:
            return
        # Only staged files belong to us. A queued preview may still read its old source.
        unused = set(paths)
        for user in self._operations.session.users:
            source = user.fields.get(("_template_source",))
            if isinstance(source, str):
                unused.discard(source)
        if self.preview.loading_path is not None:
            unused.discard(str(self.preview.loading_path))
        for source in unused:
            try:
                Path(source).unlink(missing_ok=True)
            except OSError:
                logger.exception("Cannot remove unused staged template")
            else:
                del paths[source]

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
        # A manual edit takes ownership even if the user later retypes the imported value.
        self._share_restore.pop(path, None)
        if path == ("_template_source",):
            restore = self._share_restore.copy()
            self._share_restore.clear()
            for field, previous in restore.items():
                self.set_value(field, previous)
            source = str(value or "").strip()
            if source and not str(self.value(("template", "alias")) or "").strip():
                self.set_value(("template", "alias"), Path(source).stem)
        if path in {("_template_source",), ("selected_area",)}:
            self._refresh_preview()

    def _refresh_preview(self) -> None:
        try:
            area = self._selected_area()
        except ValueError, TypeError:
            self.preview.set_source(None, None, tr_lazy("config.validation.selected_area_format"))
            return
        if area is not None:
            try:
                validate_area_box(area)
            except PydanticCustomError as error:
                self.preview.set_source(None, None, area_error_message(error.type))
                return
        self.preview.set_source(self._image_path(), area)

    def _handle_action(self, path: FieldPath) -> None:
        if path == ("_template_source",):
            self._pick_template_source()
        elif path == ("selected_area",):
            self._operations.run_modal(self._open_area_editor)

    def _current_user(self) -> UserDraft | None:
        session = self._operations.session
        if self._operations.closing or session.selected_key is None:
            return None
        return session.get_user(session.selected_key)

    def _pick_template_source(self) -> None:
        user = self._current_user()
        file_path = self._operations.run_modal(
            lambda: QFileDialog.getOpenFileName(
                self, tr("config.template_dialog.title"), "", tr("config.template_dialog.filter")
            )[0]
        )
        if file_path and user is not None and user is self._current_user():
            if Path(file_path).suffix.lower() == ".wplace":
                self._import_template(Path(file_path))
            else:
                self.set_value(("_template_source",), file_path)

    def _import_template(self, path: Path | None = None) -> None:
        if user := self._current_user():
            self._operations.run_modal(lambda: self._open_import(path, user))

    def _open_import(self, path: Path | None, user: UserDraft) -> None:
        if self._staging is None:
            try:
                self._staging = TemporaryDirectory(prefix="wplace-share-", ignore_cleanup_errors=True)
            except OSError:
                InfoBar.warning(
                    tr("config.template_dialog.title"), tr("config.template.read_failed"), parent=self.window()
                )
                return
            self.destroyed.connect(self._staging.cleanup)
        directory = Path(self._staging.name)
        dialog = (
            CaptureDialog(self.window(), directory) if path is None else ShareDialog(self.window(), path, directory)
        )
        try:
            accepted = dialog.exec() == int(dialog.DialogCode.Accepted)
            if isinstance(dialog, ShareDialog) and dialog.error:
                InfoBar.warning(
                    tr("config.template_dialog.title"), dialog.error.resolve(), duration=6000, parent=self.window()
                )
            if not accepted or user is not self._current_user() or not (source := dialog.take_source()):
                return
            self._source.original_paths[source] = dialog.display_name
            updates: dict[FieldPath, RawValue] = {
                ("template", "alias"): dialog.name,
                ("template", "coords"): dialog.coords,
                ("selected_area",): "",
            }
            # Detach undo state while set_value emits synchronous field changes.
            restore = self._share_restore.copy()
            self._share_restore.clear()
            for field, value in updates.items():
                if field not in restore:
                    restore[field] = self.value(field)
                self.set_value(field, value)
            self.set_value(("_template_source",), source)
            self._share_restore.update(restore)
            if dialog.unlocked:
                InfoBar.info(tr("config.share.title"), tr("config.share.unlocked"), duration=8000, parent=self.window())
        finally:
            dialog.deleteLater()

    def _open_area_editor(self) -> None:
        user = self._current_user()
        if user is None:
            return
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
        if dialog.exec() == int(dialog.DialogCode.Accepted) and user is self._current_user():
            area = dialog.result_area
            if dialog.result_image_path and dialog.result_image_path != image_path:
                self.set_value(("_template_source",), dialog.result_image_path)
            self.set_value(("selected_area",), "" if area is None else ",".join(str(item) for item in area))
        dialog.deleteLater()
