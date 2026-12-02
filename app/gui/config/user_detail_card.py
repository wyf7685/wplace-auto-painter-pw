lazy import weakref
lazy from pathlib import Path
lazy from typing import Any

from PySide6.QtCore import Qt, Signal
from qfluentwidgets import ElevatedCardWidget
lazy from PySide6.QtWidgets import QFileDialog, QFormLayout, QHBoxLayout, QVBoxLayout, QWidget
lazy from qfluentwidgets import (
    CheckBox,
    ComboBox,
    InfoBar,
    LineEdit,
    PushButton,
    SmoothScrollArea,
    SpinBox,
    StrongBodyLabel,
    TextEdit,
)

lazy from app.i18n import tr
lazy from app.log import logger

lazy from .area_editor_dialog import AreaEditorDialog
lazy from .editor import ConfigEditorWidget
lazy from .help_hint import help_field_label
lazy from .preferred_colors import PreferredColorsEditor
lazy from .user_draft import format_selected_area, parse_selected_area, resolve_template_image


class UserDetailCard(ElevatedCardWidget):
    user_loaded = Signal(dict)

    def __init__(self, parent: ConfigEditorWidget) -> None:
        super().__init__(parent)
        self._editor_ref = weakref.ref(parent)

        self._build_widgets()
        self._build_layout()
        self.user_loaded.connect(self.load_user)

    def _build_widgets(self) -> None:
        self.identifier_edit = LineEdit()
        self.identifier_edit.setPlaceholderText(tr("config.placeholder.identifier"))

        self.token_edit = TextEdit()
        self.token_edit.setPlaceholderText(tr("config.placeholder.token"))
        self.token_edit.setFixedHeight(80)

        self.cf_clearance_edit = TextEdit()
        self.cf_clearance_edit.setPlaceholderText(tr("config.placeholder.cf_clearance"))
        self.cf_clearance_edit.setFixedHeight(60)

        self.file_id_edit = LineEdit()
        self.file_id_edit.setPlaceholderText(tr("config.placeholder.file_id"))

        self.coords_edit = LineEdit()
        self.coords_edit.setPlaceholderText(tr("config.placeholder.coords"))

        self.template_source_edit = LineEdit()
        self.template_source_edit.setPlaceholderText(tr("config.placeholder.template_source"))
        self.template_source_btn = PushButton(tr("config.template_source.browse"))
        self.template_source_btn.clicked.connect(self._pick_template_source)

        self.selected_area_edit = LineEdit()
        self.selected_area_edit.setPlaceholderText(tr("config.placeholder.selected_area"))
        self.edit_area_btn = PushButton(tr("config.selected_area.edit"))
        self.edit_area_btn.clicked.connect(self._open_area_editor)

        self.preferred_colors_editor = PreferredColorsEditor()
        self.paint_input_mode_cb = ComboBox()
        self._paint_input_mode_values = ["click", "space_drag", "space_drag_retrace"]
        self._paint_input_mode_index = {value: index for index, value in enumerate(self._paint_input_mode_values)}
        self.paint_input_mode_cb.addItems(
            [
                tr("config.paint_input_mode.click"),
                tr("config.paint_input_mode.space_drag"),
                tr("config.paint_input_mode.space_drag_retrace"),
            ]
        )

        self.min_charges_spin = SpinBox()
        self.min_charges_spin.setRange(1, 1_000_000)
        self.min_charges_spin.setValue(30)

        self.max_charges_spin = SpinBox()
        self.max_enable_cb = CheckBox(tr("config.max_enable"))
        self.max_enable_cb.toggled.connect(self.max_charges_spin.setEnabled)
        self.max_charges_spin.setRange(1, 1_000_000)
        self.max_charges_spin.setEnabled(False)

        self.auto_purchase_cb = ComboBox()
        self._auto_purchase_values = ["none", "max_charges", "charges"]
        self._auto_purchase_index = {value: index for index, value in enumerate(self._auto_purchase_values)}
        self.auto_purchase_cb.addItems(
            [
                tr("config.auto_purchase.none"),
                tr("config.auto_purchase.max_charges"),
                tr("config.auto_purchase.charges"),
            ]
        )
        self.auto_purchase_cb.currentIndexChanged.connect(self._sync_auto_purchase_fields)

        self.auto_target_spin = SpinBox()
        self.auto_target_spin.setRange(0, 1_000_000)

        self.auto_retain_spin = SpinBox()
        self.auto_retain_spin.setRange(0, 1_000_000_000)

    @property
    def editor(self) -> ConfigEditorWidget:
        editor = self._editor_ref()
        if editor is None:
            raise RuntimeError("Editor reference lost")
        return editor

    def _build_layout(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        layout.addWidget(StrongBodyLabel(tr("config.user_profile.title")))

        form_host = QWidget(self)
        form_host.setObjectName("userProfileFormHost")
        form = QFormLayout(form_host)
        form.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(12)
        form.setContentsMargins(4, 4, 8, 8)

        form.addRow(tr("config.field.identifier"), self.identifier_edit)
        form.addRow(tr("config.field.token"), self.token_edit)
        form.addRow(
            help_field_label("config.field.cf_clearance", "config.help.cf_clearance", form_host),
            self.cf_clearance_edit,
        )
        form.addRow(
            help_field_label("config.field.template_file_id", "config.help.template_file_id", form_host),
            self.file_id_edit,
        )
        form.addRow(
            help_field_label("config.field.template_coords", "config.help.template_coords", form_host),
            self.coords_edit,
        )

        source_row = QHBoxLayout()
        source_row.addWidget(self.template_source_edit)
        source_row.addWidget(self.template_source_btn)
        form.addRow(
            help_field_label("config.field.template_source", "config.help.template_source", form_host),
            source_row,
        )

        selected_area_row = QHBoxLayout()
        selected_area_row.addWidget(self.selected_area_edit)
        selected_area_row.addWidget(self.edit_area_btn)
        form.addRow(
            help_field_label("config.field.selected_area", "config.help.selected_area", form_host),
            selected_area_row,
        )

        form.addRow(
            help_field_label("config.field.preferred_colors", "config.help.preferred_colors", form_host),
            self.preferred_colors_editor,
        )
        form.addRow(
            help_field_label("config.field.paint_input_mode", "config.help.paint_input_mode", form_host),
            self.paint_input_mode_cb,
        )
        form.addRow(
            help_field_label("config.field.min_paint_charges", "config.help.min_paint_charges", form_host),
            self.min_charges_spin,
        )

        max_row = QHBoxLayout()
        max_row.addWidget(self.max_enable_cb)
        max_row.addWidget(self.max_charges_spin)
        max_row.addStretch()
        form.addRow(
            help_field_label("config.field.max_paint_charges", "config.help.max_paint_charges", form_host),
            max_row,
        )

        form.addRow(
            help_field_label("config.field.auto_purchase", "config.help.auto_purchase", form_host),
            self.auto_purchase_cb,
        )
        form.addRow(
            help_field_label("config.field.auto_target_max", "config.help.auto_target_max", form_host),
            self.auto_target_spin,
        )
        form.addRow(
            help_field_label("config.field.auto_retain_droplets", "config.help.auto_retain_droplets", form_host),
            self.auto_retain_spin,
        )

        scroll = SmoothScrollArea(self)
        scroll.setObjectName("userProfileScroll")
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        if scroll_viewport := scroll.viewport():
            scroll_viewport.setObjectName("userProfileViewport")
        scroll.setStyleSheet(
            "QScrollArea#userProfileScroll { background: transparent; border: none; }"
            "QWidget#userProfileViewport { background: transparent; }"
            "QWidget#userProfileFormHost { background: transparent; }"
        )
        scroll.setWidget(form_host)

        layout.addWidget(scroll, stretch=1)

    def _set_template_source(self, file_path: str) -> None:
        self.template_source_edit.setText(file_path)
        if not self.file_id_edit.text().strip():
            self.file_id_edit.setText(Path(file_path).stem)

    def _pick_template_source(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            tr("config.template_dialog.title"),
            "",
            tr("config.template_dialog.filter"),
        )
        if file_path:
            self._set_template_source(file_path)

    def _current_auto_purchase_value(self) -> str:
        index = self.auto_purchase_cb.currentIndex()
        if 0 <= index < len(self._auto_purchase_values):
            return self._auto_purchase_values[index]
        return "none"

    def _sync_auto_purchase_fields(self) -> None:
        choice = self._current_auto_purchase_value()
        is_max = choice == "max_charges"
        is_none = choice == "none"

        self.auto_target_spin.setEnabled(is_max)
        self.auto_retain_spin.setEnabled(not is_none)

    def _get_current_editor_image_path(self) -> str | None:
        source = self.template_source_edit.text().strip()
        if source:
            source_path = Path(source)
            if source_path.is_file():
                return str(source_path)

        file_id = self.file_id_edit.text().strip()
        template_path = resolve_template_image(file_id)
        if template_path is None:
            return None
        return str(template_path)

    def _open_area_editor(self) -> None:
        try:
            selected_area = parse_selected_area(self.selected_area_edit.text())
        except Exception as exc:
            logger.exception(
                "Failed to parse selected area before opening area editor; user={!r}, template_file_id={!r}, "
                "selected_area={!r}",
                self.identifier_edit.text(),
                self.file_id_edit.text(),
                self.selected_area_edit.text(),
            )
            InfoBar.warning(
                title=tr("config.selected_area.title"),
                content=tr("config.selected_area.parse_failed", detail=str(exc)),
                **self.editor.infobar_options(duration=5000),
            )
            return

        image_path = self._get_current_editor_image_path()

        dialog = AreaEditorDialog(self.editor, image_path=image_path, selected_area=selected_area)
        if dialog.exec() != int(dialog.DialogCode.Accepted):
            return

        self.selected_area_edit.setText(format_selected_area(dialog.result_area))
        if dialog.result_image_path:
            self._set_template_source(dialog.result_image_path)

    def load_user(self, user: dict[str, Any]) -> None:
        self.identifier_edit.setText(str(user.get("identifier") or ""))

        creds = user.get("credentials", {})
        self.token_edit.setText(str(creds.get("token") or ""))
        self.cf_clearance_edit.setText(str(creds.get("cf_clearance") or ""))

        template = user.get("template", {})
        self.file_id_edit.setText(str(template.get("file_id") or ""))
        self.coords_edit.setText(str(template.get("coords") or ""))
        self.template_source_edit.setText(str(user.get("_template_source") or ""))

        selected_area = user.get("selected_area")
        self.selected_area_edit.setText(
            format_selected_area(selected_area if isinstance(selected_area, tuple) else None)
        )

        self.preferred_colors_editor.set_colors(list(user.get("preferred_colors") or []))
        paint_input_mode = str(user.get("paint_input_mode") or "click")
        self.paint_input_mode_cb.setCurrentIndex(self._paint_input_mode_index.get(paint_input_mode, 0))
        self.min_charges_spin.setValue(int(user.get("min_paint_charges") or 30))

        max_charges = user.get("max_paint_charges")
        has_max = isinstance(max_charges, int)
        self.max_enable_cb.setChecked(has_max)
        self.max_charges_spin.setEnabled(has_max)
        self.max_charges_spin.setValue(int(max_charges or 1))

        auto_purchase = user.get("auto_purchase")
        if not isinstance(auto_purchase, dict):
            self.auto_purchase_cb.setCurrentIndex(self._auto_purchase_index["none"])
            self.auto_target_spin.setValue(0)
            self.auto_retain_spin.setValue(0)
        else:
            choice = str(auto_purchase.get("type") or "none")
            self.auto_purchase_cb.setCurrentIndex(self._auto_purchase_index.get(choice, 0))
            self.auto_target_spin.setValue(int(auto_purchase.get("target_max") or 0))
            self.auto_retain_spin.setValue(int(auto_purchase.get("retain_droplets") or 0))

        self._sync_auto_purchase_fields()

    def save_to_user(self) -> dict[str, Any]:
        selected_area = parse_selected_area(self.selected_area_edit.text())
        self.selected_area_edit.setText(format_selected_area(selected_area))
        source = self.template_source_edit.text().strip()
        file_id = self.file_id_edit.text().strip()
        if not file_id and source:
            file_id = Path(source).stem
            self.file_id_edit.setText(file_id)

        auto_choice = self._current_auto_purchase_value()
        auto_purchase: dict[str, Any] | None
        if auto_choice == "none":
            auto_purchase = None
        elif auto_choice == "max_charges":
            auto_purchase = {
                "type": "max_charges",
                "target_max": int(self.auto_target_spin.value()) or None,
                "retain_droplets": int(self.auto_retain_spin.value()),
            }
        else:
            auto_purchase = {
                "type": "charges",
                "retain_droplets": int(self.auto_retain_spin.value()),
            }

        return {
            "identifier": self.identifier_edit.text().strip(),
            "credentials": {
                "token": self.token_edit.toPlainText().strip(),
                "cf_clearance": self.cf_clearance_edit.toPlainText().strip(),
            },
            "template": {
                "file_id": file_id,
                "coords": self.coords_edit.text().strip(),
            },
            "selected_area": selected_area,
            "preferred_colors": self.preferred_colors_editor.colors(),
            "paint_input_mode": self._paint_input_mode_values[self.paint_input_mode_cb.currentIndex()],
            "auto_purchase": auto_purchase,
            "min_paint_charges": int(self.min_charges_spin.value()),
            "max_paint_charges": int(self.max_charges_spin.value()) if self.max_enable_cb.isChecked() else None,
            "_template_source": source,
        }
