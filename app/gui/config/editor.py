import dataclasses
lazy import json
lazy import shutil
lazy from collections import OrderedDict
lazy from copy import deepcopy
lazy from pathlib import Path
lazy from typing import Any, Literal

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QHBoxLayout, QMessageBox, QSplitter, QVBoxLayout, QWidget
lazy from pydantic import ValidationError
lazy from PySide6.QtCore import Qt, QTimer
lazy from qfluentwidgets import (
    BodyLabel,
    CheckBox,
    ComboBox,
    ElevatedCardWidget,
    InfoBar,
    InfoBarPosition,
    LineEdit,
    ListWidget,
    PrimaryPushButton,
    PushButton,
    StrongBodyLabel,
    SubtitleLabel,
)

lazy from app.config import Config, export_config_schema
lazy from app.const import CONFIG_FILE, TEMPLATES_DIR
lazy from app.i18n import lang, tr
lazy from app.log import logger
lazy from app.schemas import WplacePixelCoords

lazy from .constants import BROWSER_TYPES, LANGUAGE_CODES, LOG_LEVELS
lazy from .help_hint import help_field_label
lazy from .user_detail_card import UserDetailCard
lazy from .user_draft import deep_ordered, default_user, normalize_user

type ConfigField = Literal[
    "identifier",
    "token",
    "template_file_id",
    "template_coords",
    "template_source",
    "selected_area",
    "preferred_colors",
    "min_paint_charges",
    "max_paint_charges",
    "auto_purchase",
]


@dataclasses.dataclass(frozen=True, slots=True)
class ConfigSaveResult:
    error: str | None = None
    user_index: int | None = None
    field: ConfigField | None = None

    @property
    def success(self) -> bool:
        return self.error is None


class _ConfigFieldError(ValueError):
    def __init__(self, message: str, *, user_index: int, field: ConfigField) -> None:
        super().__init__(message)
        self.user_index = user_index
        self.field = field


class ConfigEditorWidget(QWidget):
    """Fluent configuration editor with modular widgets and pydantic validation."""

    config_saved = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._users: list[OrderedDict[str, Any]] = []
        self._current_user_row = -1
        self._saved_snapshot: OrderedDict[str, Any] | None = None

        self._build_widgets()
        self._build_layout()
        self.load_from_disk()

    def _build_widgets(self) -> None:
        self.title_label = SubtitleLabel(tr("config.title"))

        self.browser_cb = ComboBox()
        self.browser_cb.addItems(BROWSER_TYPES)

        self.log_level_cb = ComboBox()
        self.log_level_cb.addItems(LOG_LEVELS)

        self.language_cb = ComboBox()
        self._language_codes = LANGUAGE_CODES
        self._language_index = {code: index for index, code in enumerate(self._language_codes)}
        self.language_cb.addItems([tr(f"language.{code.lower()}") for code in self._language_codes])

        self.proxy_edit = LineEdit()
        self.proxy_edit.setPlaceholderText(tr("config.placeholder.proxy"))

        self.check_update_cb = CheckBox(tr("config.flag.check_update"))
        self.disable_notifications_cb = CheckBox(tr("config.flag.disable_notifications"))

        self.users_list = ListWidget()
        self.users_list.currentRowChanged.connect(self._on_user_changed)

        self.add_user_btn = PrimaryPushButton(tr("config.user.add"))
        self.add_user_btn.clicked.connect(self._add_user)

        self.remove_user_btn = PushButton(tr("config.user.remove"))
        self.remove_user_btn.clicked.connect(self._remove_user)

        self.user_detail_card = UserDetailCard(self)

    def _build_layout(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)
        root.addWidget(self.title_label)

        root.addWidget(self._build_global_card())

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(2)
        splitter.addWidget(self._build_users_list_card())
        splitter.addWidget(self.user_detail_card)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 5)

        root.addWidget(splitter, stretch=1)

    def _build_global_card(self) -> QWidget:
        card = ElevatedCardWidget(self)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        layout.addWidget(StrongBodyLabel(tr("config.global.title")))

        top_row = QHBoxLayout()
        top_row.setSpacing(12)

        browser_col = QVBoxLayout()
        browser_col.setSpacing(4)
        browser_col.addWidget(BodyLabel(tr("config.global.browser")))
        browser_col.addWidget(self.browser_cb)

        log_level_col = QVBoxLayout()
        log_level_col.setSpacing(4)
        log_level_col.addWidget(BodyLabel(tr("config.global.log_level")))
        log_level_col.addWidget(self.log_level_cb)

        language_col = QVBoxLayout()
        language_col.setSpacing(4)
        language_col.addWidget(BodyLabel(tr("config.global.language")))
        language_col.addWidget(self.language_cb)

        proxy_col = QVBoxLayout()
        proxy_col.setSpacing(4)
        proxy_col.addWidget(help_field_label("config.global.proxy", "config.help.proxy", card))
        proxy_col.addWidget(self.proxy_edit)

        top_row.addLayout(browser_col, 2)
        top_row.addLayout(log_level_col, 2)
        top_row.addLayout(language_col, 2)
        top_row.addLayout(proxy_col, 4)
        layout.addLayout(top_row)

        flags_row = QHBoxLayout()
        flags_row.setSpacing(10)
        flags_row.addWidget(self.check_update_cb)
        flags_row.addWidget(self.disable_notifications_cb)
        flags_row.addStretch()
        layout.addLayout(flags_row)
        return card

    def _build_users_list_card(self) -> QWidget:
        card = ElevatedCardWidget(self)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)

        layout.addWidget(StrongBodyLabel(tr("config.users.title")))
        layout.addWidget(self.users_list, stretch=1)

        actions = QHBoxLayout()
        actions.addWidget(self.add_user_btn)
        actions.addWidget(self.remove_user_btn)
        layout.addLayout(actions)

        return card

    def infobar_options(self, *, duration: int = 3000) -> dict[str, Any]:
        return {
            "orient": Qt.Orientation.Horizontal,
            "isClosable": True,
            "position": InfoBarPosition.TOP_RIGHT,
            "duration": duration,
            "parent": self,
        }

    def focus_save_error(self, result: ConfigSaveResult) -> None:
        if result.user_index is None or result.field is None:
            return

        self.users_list.setCurrentRow(result.user_index)
        field_widgets: dict[ConfigField, QWidget] = {
            "identifier": self.user_detail_card.identifier_edit,
            "token": self.user_detail_card.token_edit,
            "template_file_id": self.user_detail_card.file_id_edit,
            "template_coords": self.user_detail_card.coords_edit,
            "template_source": self.user_detail_card.template_source_edit,
            "selected_area": self.user_detail_card.selected_area_edit,
            "preferred_colors": self.user_detail_card.preferred_colors_editor,
            "min_paint_charges": self.user_detail_card.min_charges_spin,
            "max_paint_charges": self.user_detail_card.max_charges_spin,
            "auto_purchase": self.user_detail_card.auto_purchase_cb,
        }
        QTimer.singleShot(0, field_widgets[result.field].setFocus)

    def _current_language_code(self) -> str:
        index = self.language_cb.currentIndex()
        if 0 <= index < len(self._language_codes):
            return self._language_codes[index]
        return "zh_CN"

    def _validation_result(self, exc: ValidationError) -> ConfigSaveResult:
        error = exc.errors(include_url=False, include_context=False, include_input=False)[0]
        location = error.get("loc", ())
        detail = str(error.get("msg") or tr("config.validation.invalid_value"))
        user_index = (
            location[1] if len(location) > 1 and location[0] == "users" and isinstance(location[1], int) else None
        )
        if user_index is None or not 0 <= user_index < len(self._users):
            return ConfigSaveResult(error=tr("config.validation.invalid_value", detail=detail))

        location_parts = {str(part) for part in location[2:]}
        field: ConfigField | None = None
        if "identifier" in location_parts:
            field = "identifier"
        elif "token" in location_parts or "credentials" in location_parts:
            field = "token"
        elif "file_id" in location_parts:
            field = "template_file_id"
        elif "coords" in location_parts:
            field = "template_coords"
        elif "selected_area" in location_parts:
            field = "selected_area"
        elif "preferred_colors" in location_parts:
            field = "preferred_colors"
        elif "min_paint_charges" in location_parts:
            field = "min_paint_charges"
        elif "max_paint_charges" in location_parts:
            field = "max_paint_charges"
        elif "auto_purchase" in location_parts:
            field = "auto_purchase"

        identifier = str(self._users[user_index].get("identifier") or user_index + 1)
        return ConfigSaveResult(
            error=tr("config.validation.user_invalid", identifier=identifier, detail=detail),
            user_index=user_index,
            field=field,
        )

    def _snapshot(self) -> OrderedDict[str, Any]:
        snapshot = {
            "users": deepcopy(self._users),
            "browser": self.browser_cb.currentText(),
            "proxy": self.proxy_edit.text().strip(),
            "log_level": self.log_level_cb.currentText(),
            "check_update": self.check_update_cb.isChecked(),
            "disable_notifications": self.disable_notifications_cb.isChecked(),
            "language": self._current_language_code(),
        }
        return deep_ordered(snapshot)

    def has_unsaved_changes(self) -> bool:
        try:
            self._store_current_user()
        except Exception:
            logger.exception(
                "Failed to inspect unsaved GUI configuration changes; config_file={!s}, current_user_row={}, "
                "user_count={}; treating draft as modified",
                CONFIG_FILE,
                self._current_user_row,
                len(self._users),
            )
            return True
        return self._snapshot() != self._saved_snapshot

    def load_from_disk(self) -> None:
        raw: dict[str, Any] = {}
        if CONFIG_FILE.is_file():
            try:
                raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.exception(
                    "Failed to read GUI configuration; config_file={!s}; loading default editor values",
                    CONFIG_FILE,
                )
                InfoBar.warning(
                    title=tr("config.title"),
                    content=tr("config.load.parse_failed", detail=str(exc)),
                    **self.infobar_options(),
                )

        language = str(raw.get("language") or "zh_CN")
        self.language_cb.setCurrentIndex(self._language_index.get(language, 0))

        self.browser_cb.setCurrentText(str(raw.get("browser") or "chromium"))
        self.log_level_cb.setCurrentText(str(raw.get("log_level") or "DEBUG"))
        self.proxy_edit.setText(str(raw.get("proxy") or ""))
        self.check_update_cb.setChecked(bool(raw.get("check_update", True)))
        self.check_update_cb.setToolTip(tr("config.flag.check_update.tooltip"))
        self.disable_notifications_cb.setChecked(bool(raw.get("disable_notifications", False)))
        self.disable_notifications_cb.setToolTip(tr("config.flag.disable_notifications.tooltip"))

        users = raw.get("users")
        if not isinstance(users, list):
            users = []
        self._users = [normalize_user(u) for u in users if isinstance(u, dict)]

        if not self._users:
            self._users = [default_user("user-1")]

        self.users_list.clear()
        for user in self._users:
            self.users_list.addItem(str(user["identifier"]))

        self.users_list.setCurrentRow(0)
        self._saved_snapshot = self._snapshot()

    def _on_user_changed(self, row: int) -> None:
        if self._current_user_row >= 0:
            try:
                self._store_current_user()
            except Exception as exc:
                logger.exception(
                    "Failed to store user draft before switching users; config_file={!s}, previous_user_row={}, "
                    "requested_user_row={}, user_count={}; keeping previous selection",
                    CONFIG_FILE,
                    self._current_user_row,
                    row,
                    len(self._users),
                )
                InfoBar.warning(
                    title=tr("config.title"),
                    content=tr("config.user.switch_failed", detail=str(exc)),
                    **self.infobar_options(),
                )
                self.users_list.blockSignals(True)
                self.users_list.setCurrentRow(self._current_user_row)
                self.users_list.blockSignals(False)
                return

        if row < 0 or row >= len(self._users):
            self._current_user_row = -1
            return

        self._current_user_row = row
        self._load_user(row)

    def _load_user(self, row: int) -> None:
        user = self._users[row]
        self.user_detail_card.user_loaded.emit(user)

    def _store_current_user(self) -> None:
        row = self._current_user_row
        if row < 0 or row >= len(self._users):
            return

        try:
            user = self.user_detail_card.save_to_user()
        except ValueError as exc:
            raise _ConfigFieldError(
                tr("config.validation.selected_area_format"),
                user_index=row,
                field="selected_area",
            ) from exc

        self._users[row] = deep_ordered(user)

        if (item := self.users_list.item(row)) is not None:
            item.setText(str(user.get("identifier") or f"user-{row + 1}"))

    def _add_user(self) -> None:
        if self._current_user_row >= 0:
            try:
                self._store_current_user()
            except Exception as exc:
                logger.exception(
                    "Failed to store user draft before adding a user; config_file={!s}, current_user_row={}, "
                    "user_count={}",
                    CONFIG_FILE,
                    self._current_user_row,
                    len(self._users),
                )
                InfoBar.warning(
                    title=tr("config.title"),
                    content=tr("config.user.add_failed", detail=str(exc)),
                    **self.infobar_options(duration=-1),
                )
                return

        base = "user"
        idx = 1
        existing = {str(u.get("identifier")) for u in self._users}
        while f"{base}-{idx}" in existing:
            idx += 1

        user = default_user(f"{base}-{idx}")
        self._users.append(user)
        self.users_list.addItem(str(user["identifier"]))
        self.users_list.setCurrentRow(self.users_list.count() - 1)

    def _remove_user(self) -> None:
        row = self.users_list.currentRow()
        if row < 0 or row >= len(self._users):
            return

        if len(self._users) == 1:
            InfoBar.warning(
                title=tr("config.title"),
                content=tr("config.user.at_least_one"),
                **self.infobar_options(),
            )
            return
        identifier = str(self._users[row].get("identifier") or "")
        choice = QMessageBox.question(
            self,
            tr("config.user.remove_confirm.title"),
            tr("config.user.remove_confirm.content", identifier=identifier),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if choice != QMessageBox.StandardButton.Yes:
            return

        # Mutating the list emits currentRowChanged, which would make _on_user_changed
        # flush the detail card (still holding the removed user) into a now-shifted row.
        self.users_list.blockSignals(True)
        del self._users[row]
        self.users_list.takeItem(row)
        target = min(row, len(self._users) - 1)
        self.users_list.setCurrentRow(target)
        self.users_list.blockSignals(False)

        self._current_user_row = -1
        self._on_user_changed(target)

    def save_to_disk(self, show_message: bool = True) -> ConfigSaveResult:
        selected_language = self._current_language_code()
        stage = "store_current_user"
        user_index = self._current_user_row
        source = ""
        dest: Path | None = None
        try:
            self._store_current_user()
            source_user_indices: list[int] = []

            users_payload: list[dict[str, Any]] = []
            seen_identifiers: set[str] = set()
            for user_index, user in enumerate(self._users):
                stage = "validate_user"
                dest = None
                identifier = str(user["identifier"] or "").strip()
                token = str(user["credentials"]["token"] or "").strip()
                file_id = str(user["template"]["file_id"] or "").strip()
                coords_text = str(user["template"]["coords"] or "").strip()
                source = str(user.get("_template_source") or "").strip()

                if not identifier:
                    raise _ConfigFieldError(
                        tr("config.validation.identifier_empty"),
                        user_index=user_index,
                        field="identifier",
                    )
                if identifier in seen_identifiers:
                    raise _ConfigFieldError(
                        tr("config.validation.identifier_duplicate", identifier=identifier),
                        user_index=user_index,
                        field="identifier",
                    )
                seen_identifiers.add(identifier)
                if not token:
                    raise _ConfigFieldError(
                        tr("config.validation.token_empty", identifier=identifier),
                        user_index=user_index,
                        field="token",
                    )
                if not file_id:
                    raise _ConfigFieldError(
                        tr("config.validation.template_file_id_empty", identifier=identifier),
                        user_index=user_index,
                        field="template_file_id",
                    )
                if not coords_text:
                    raise _ConfigFieldError(
                        tr("config.validation.template_coords_empty", identifier=identifier),
                        user_index=user_index,
                        field="template_coords",
                    )

                try:
                    coords = WplacePixelCoords.parse(coords_text)
                except ValueError as exc:
                    raise _ConfigFieldError(
                        tr("config.validation.template_coords_invalid", identifier=identifier),
                        user_index=user_index,
                        field="template_coords",
                    ) from exc

                selected_area = user["selected_area"]
                if selected_area is not None:
                    x, y, width, height = selected_area
                    if x < 0 or y < 0:
                        raise _ConfigFieldError(
                            tr("config.validation.selected_area_origin", identifier=identifier),
                            user_index=user_index,
                            field="selected_area",
                        )
                    if width <= 0 or height <= 0:
                        raise _ConfigFieldError(
                            tr("config.validation.selected_area_size", identifier=identifier),
                            user_index=user_index,
                            field="selected_area",
                        )

                min_charges = int(user["min_paint_charges"])
                max_charges = user["max_paint_charges"]
                if max_charges is not None and int(max_charges) < min_charges:
                    raise _ConfigFieldError(
                        tr("config.validation.max_charges_too_low", identifier=identifier),
                        user_index=user_index,
                        field="max_paint_charges",
                    )

                user_payload = {
                    "identifier": identifier,
                    "credentials": {
                        "token": token,
                        "cf_clearance": user["credentials"]["cf_clearance"] or None,
                    },
                    "template": {
                        "file_id": file_id,
                        "coords": {
                            "tlx": coords.tlx,
                            "tly": coords.tly,
                            "pxx": coords.pxx,
                            "pxy": coords.pxy,
                        },
                    },
                    "selected_area": selected_area,
                    "preferred_colors": user["preferred_colors"],
                    "paint_input_mode": user["paint_input_mode"],
                    "auto_purchase": user["auto_purchase"],
                    "min_paint_charges": min_charges,
                    "max_paint_charges": max_charges,
                }

                stage = "prepare_template"
                if source:
                    src = Path(source)
                    if not src.is_file():
                        raise _ConfigFieldError(
                            tr("config.validation.template_source_missing", path=source),
                            user_index=user_index,
                            field="template_source",
                        )
                    dest = TEMPLATES_DIR / f"{file_id}.png"
                    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
                    if src.resolve() != dest.resolve():
                        shutil.copy2(src, dest)
                    source_user_indices.append(user_index)
                else:
                    dest = TEMPLATES_DIR / f"{file_id}.png"
                    if not dest.is_file() or dest.stat().st_size == 0:
                        raise _ConfigFieldError(
                            tr("config.validation.template_image_missing", path=dest),
                            user_index=user_index,
                            field="template_source",
                        )

                users_payload.append(user_payload)

            payload: dict[str, Any] = {
                "users": users_payload,
                "browser": self.browser_cb.currentText(),
                "proxy": self.proxy_edit.text().strip() or None,
                "log_level": self.log_level_cb.currentText(),
                "check_update": self.check_update_cb.isChecked(),
                "disable_notifications": self.disable_notifications_cb.isChecked(),
                "language": selected_language,
            }

            stage = "validate_config"
            config = Config.model_validate(payload)
            stage = "export_config_schema"
            export_config_schema()
            stage = "save_config"
            config.save()
            stage = "refresh_saved_draft"
            for user_index in source_user_indices:
                self._users[user_index]["_template_source"] = ""
            if self._current_user_row in source_user_indices:
                self.user_detail_card.template_source_edit.clear()
            self._saved_snapshot = self._snapshot()

        except _ConfigFieldError as exc:
            logger.exception(
                "Failed to save GUI configuration: invalid field; config_file={!s}, stage={}, user_index={}, "
                "field={}, user_count={}, show_message={}",
                CONFIG_FILE,
                stage,
                exc.user_index,
                exc.field,
                len(self._users),
                show_message,
            )
            result = ConfigSaveResult(error=str(exc), user_index=exc.user_index, field=exc.field)
            if show_message:
                InfoBar.error(
                    title=tr("config.save.validation_error.title"),
                    content=result.error or tr("controller.invalid_config.content"),
                    **self.infobar_options(duration=-1),
                )
                self.focus_save_error(result)
            return result
        except ValidationError as exc:
            result = self._validation_result(exc)
            logger.exception(
                "Failed to validate GUI configuration; config_file={!s}, user_index={}, field={}, "
                "validation_error_count={}, user_count={}, show_message={}",
                CONFIG_FILE,
                result.user_index,
                result.field,
                exc.error_count(),
                len(self._users),
                show_message,
            )
            if show_message:
                InfoBar.error(
                    title=tr("config.save.validation_error.title"),
                    content=result.error,
                    **self.infobar_options(duration=-1),
                )
            return result
        except Exception as exc:
            logger.exception(
                "Failed to save GUI configuration; config_file={!s}, stage={}, current_user_row={}, "
                "processing_user_index={}, user_count={}, template_source={!r}, template_destination={!s}, "
                "show_message={}",
                CONFIG_FILE,
                stage,
                self._current_user_row,
                user_index,
                len(self._users),
                source,
                dest,
                show_message,
            )
            result = ConfigSaveResult(error=str(exc))
            if show_message:
                InfoBar.error(
                    title=tr("config.save.failed.title"),
                    content=result.error,
                    **self.infobar_options(duration=-1),
                )
            return result
        else:
            self.config_saved.emit()
            if show_message:
                InfoBar.success(
                    title=tr("config.save.success.title"),
                    content=tr("config.save.success.content", path=CONFIG_FILE),
                    **self.infobar_options(),
                )
                if selected_language != lang.get_language():
                    InfoBar.info(
                        title=tr("config.language.change_pending.title"),
                        content=tr("config.language.change_pending.content"),
                        **self.infobar_options(),
                    )
            return ConfigSaveResult()
