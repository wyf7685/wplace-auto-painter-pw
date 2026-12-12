from collections.abc import Callable
from pathlib import Path
from typing import Any, override

from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QHBoxLayout, QMessageBox, QSplitter, QStackedWidget, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, InfoBar, InfoBarPosition, ListWidget, PrimaryPushButton, PushButton, SubtitleLabel

from app.config import read_config_document
from app.const import CONFIG_FILE, TEMPLATES_DIR
from app.i18n import lang, tr
from app.log import logger
from app.schemas.fields import FieldPath, RawValue

from .fields import GLOBAL_FIELD_GROUPS
from .form import ConfigForm
from .help_hint import HelpHintButton
from .persistence import SaveResult, save_session
from .session import ConfigEditSession
from .user_detail_card import UserDetailCard
from .validation import ValidationIssue, duplicate_identifier_issues


def _unchanged_purchase_issue(issue: ValidationIssue, previous: RawValue, value: RawValue) -> bool:
    if not isinstance(previous, dict) or not isinstance(value, dict) or len(issue.path) != 2:
        return False
    child = issue.path[1]
    mode = value.get("type")
    active = mode == "max_charges" or (mode == "charges" and child == "retain_droplets")
    return active and previous.get(child) == value.get(child)


class _LoadThread(QThread):
    def __init__(self, config_file: Path, templates_dir: Path, parent: QWidget, *, startup: bool) -> None:
        super().__init__(parent)
        self.config_file = config_file
        self.templates_dir = templates_dir
        self.startup = startup
        self.document: dict[str, RawValue] | None = None

    @override
    def run(self) -> None:
        try:
            loaded = read_config_document(self.config_file, self.templates_dir, startup=self.startup)
            if "users" in loaded and (
                not isinstance(loaded["users"], list) or any(not isinstance(user, dict) for user in loaded["users"])
            ):
                raise ValueError("Configuration users must be an array of objects")
            self.document = loaded
        except Exception:
            logger.exception("Failed to read GUI configuration; config_file={!s}", self.config_file)


class _SaveThread(QThread):
    def __init__(self, snapshot: ConfigEditSession, config_file: Path, templates_dir: Path, parent: QWidget) -> None:
        super().__init__(parent)
        self.snapshot = snapshot
        self.config_file = config_file
        self.templates_dir = templates_dir
        self.result: SaveResult | None = None

    @override
    def run(self) -> None:
        try:
            self.result = save_session(self.snapshot, config_file=self.config_file, templates_dir=self.templates_dir)
        except Exception:
            logger.exception("Unexpected configuration save failure; config_file={!s}", self.config_file)
            self.result = SaveResult((ValidationIssue(None, (), tr("config.save.unexpected_failure")),))


class ConfigEditorWidget(QWidget):
    """Own one editing session and its background save operation."""

    config_saved = Signal()
    save_finished = Signal(object)

    def __init__(self, *, config_file: Path | None = None, templates_dir: Path | None = None) -> None:
        super().__init__()
        self.config_file = CONFIG_FILE if config_file is None else config_file
        self.templates_dir = TEMPLATES_DIR if templates_dir is None else templates_dir
        self._thread: _SaveThread | None = None
        self._loader: _LoadThread | None = None
        self._callback: Callable[[SaveResult], None] | None = None
        self._show_save_message = True
        self._issues: tuple[ValidationIssue, ...] = ()
        self._issue_index = 0
        self._load_error: str | None = None
        self.session = ConfigEditSession()
        self._build_layout()
        self.reload_from_disk(startup=True)
        if app := QApplication.instance():
            app.aboutToQuit.connect(self.finish_pending_save)

    @property
    def is_saving(self) -> bool:
        # Migration can commit a configuration, so the same action gate must cover both workers.
        return self._thread is not None or self._loader is not None

    def _build_layout(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        self.title_label = SubtitleLabel(tr("config.title"))
        self.status_label = BodyLabel()
        header.addWidget(self.title_label)
        header.addStretch()
        header.addWidget(self.status_label)
        root.addLayout(header)
        self.error_summary = BodyLabel()
        self.error_summary.setWordWrap(True)
        self.error_summary.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self.error_summary)
        self.error_button = PushButton(tr("config.errors.next"))
        self.error_button.clicked.connect(self._focus_next_issue)
        root.addWidget(self.error_button)
        self.editing_host = QSplitter(Qt.Orientation.Horizontal)
        self.editing_host.setChildrenCollapsible(False)
        navigation = QWidget()
        navigation.setMinimumWidth(170)
        nav = QVBoxLayout(navigation)
        nav.setContentsMargins(0, 0, 8, 0)
        self.global_button = PushButton(tr("config.global.title"))
        self.global_button.clicked.connect(self.select_globals)
        nav.addWidget(self.global_button)
        nav.addWidget(BodyLabel(tr("config.users.title")))
        self.users_list = ListWidget()
        self.users_list.currentRowChanged.connect(self._on_user_changed)
        nav.addWidget(self.users_list, 1)
        self.add_user_btn = PrimaryPushButton(tr("config.user.add"))
        self.remove_user_btn = PushButton(tr("config.user.remove"))
        self.add_user_btn.clicked.connect(self._add_user)
        self.remove_user_btn.clicked.connect(self._remove_user)
        nav.addWidget(self.add_user_btn)
        nav.addWidget(self.remove_user_btn)
        self.editing_host.addWidget(navigation)
        self.global_form = ConfigForm(GLOBAL_FIELD_GROUPS)
        self.user_detail_card = UserDetailCard(self.templates_dir)
        self.global_form.field_changed.connect(lambda path, value: self._field_changed(None, path, value))
        self.user_detail_card.field_changed.connect(self._user_field_changed)
        self.details = QStackedWidget()
        self.details.addWidget(self.global_form)
        self.details.addWidget(self.user_detail_card)
        self.editing_host.addWidget(self.details)
        self.editing_host.setStretchFactor(0, 1)
        self.editing_host.setStretchFactor(1, 4)
        root.addWidget(self.editing_host, 1)
        self.reload_button = PushButton(tr("config.load.retry"))
        self.reload_button.clicked.connect(self.reload_from_disk)
        root.addWidget(self.reload_button)

    def reload_from_disk(self, *, startup: bool = False) -> None:
        if self.is_saving:
            return
        self._load_error = None
        if not self.config_file.exists():
            self._bind_document(None)
            return
        self.editing_host.setEnabled(False)
        self.reload_button.hide()
        self._loader = _LoadThread(self.config_file, self.templates_dir, self, startup=startup)
        self._loader.finished.connect(self._finish_load)
        self._refresh_status()
        self._loader.start()

    @Slot()
    def _finish_load(self) -> None:
        loader = self._loader
        if loader is None:
            return
        loader.wait()
        self._loader = None
        loader.deleteLater()
        if loader.document is None:
            self._load_error = tr("config.load.read_failed")
        self._bind_document(loader.document)

    def _bind_document(self, raw: dict[str, RawValue] | None) -> None:
        self.session = ConfigEditSession(raw)
        self._issues = ()
        self.global_form.bind(self.session.globals)
        self._refresh_users()
        self.editing_host.setEnabled(self._load_error is None)
        self.reload_button.setVisible(self._load_error is not None)
        if self.session.selected_key is not None:
            self.select_user(self.session.selected_key)
        else:
            self.select_globals()
        self._refresh_status()

    def _refresh_users(self) -> None:
        self.users_list.blockSignals(True)
        try:
            self.users_list.clear()
            invalid_keys = {issue.user_key for issue in self._issues}
            for user in self.session.users:
                identifier = str(user.fields[("identifier",)] or tr("config.user.unnamed"))
                if user.key in invalid_keys:
                    identifier = "! " + identifier
                self.users_list.addItem(identifier)
            if self.session.selected_key is not None:
                for row, user in enumerate(self.session.users):
                    if user.key == self.session.selected_key:
                        self.users_list.setCurrentRow(row)
                        break
            else:
                self.users_list.setCurrentRow(-1)
        finally:
            self.users_list.blockSignals(False)

    def select_globals(self) -> None:
        HelpHintButton.close_tip()
        self.session.selected_key = None
        self._refresh_users()
        self.global_form.bind(self.session.globals)
        self.details.setCurrentWidget(self.global_form)
        self._show_current_issues()
        self._refresh_status()

    def select_user(self, key: str) -> None:
        HelpHintButton.close_tip()
        user = self.session.get_user(key)
        self.session.selected_key = key
        self._refresh_users()
        self.user_detail_card.bind(user.fields)
        self.details.setCurrentWidget(self.user_detail_card)
        self._show_current_issues()
        self._refresh_status()

    def _on_user_changed(self, row: int) -> None:
        if 0 <= row < len(self.session.users):
            self.select_user(self.session.users[row].key)

    def _user_field_changed(self, path: FieldPath, value: RawValue) -> None:
        if self.session.selected_key is not None:
            self._field_changed(self.session.selected_key, path, value)

    def _field_changed(self, key: str | None, path: FieldPath, value: RawValue) -> None:
        previous = None
        if self._issues and key is not None and path == ("auto_purchase",):
            previous = self.session.get_user(key).fields[path]
        self.session.set_value(key, path, value)
        if self._issues:
            remaining = tuple(
                issue
                for issue in self._issues
                if issue.user_key != key
                or issue.path[: len(path)] != path
                or _unchanged_purchase_issue(issue, previous, value)
            )
            changed = len(remaining) != len(self._issues)
            self._issues = remaining
            if path == ("identifier",):
                self._refresh_identifier_issues()
            if changed or path == ("identifier",):
                self._refresh_users()
            self._show_current_issues()
        elif path == ("identifier",):
            self._refresh_users()
        self._refresh_status()

    def _refresh_identifier_issues(self) -> None:
        if any(issue.code == "identifier_duplicate" for issue in self._issues):
            self._issues = tuple(issue for issue in self._issues if issue.code != "identifier_duplicate")
            self._issues += duplicate_identifier_issues(self.session)
            self._issue_index = 0

    def _add_user(self) -> None:
        user = self.session.add_user()
        self.select_user(user.key)

    def _remove_user(self) -> None:
        key = self.session.selected_key
        if key is None:
            return
        if len(self.session.users) == 1:
            InfoBar.warning(tr("config.title"), tr("config.user.at_least_one"), **self.infobar_options())
            return
        identifier = self.session.get_user(key).fields[("identifier",)]
        if (
            QMessageBox.question(
                self,
                tr("config.user.remove_confirm.title"),
                tr("config.user.remove_confirm.content", identifier=identifier),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self.session.remove_user(key)
        self._issues = tuple(issue for issue in self._issues if issue.user_key != key)
        self._refresh_identifier_issues()
        if self.session.selected_key is not None:
            self.select_user(self.session.selected_key)

    def has_unsaved_changes(self) -> bool:
        return self.session.has_unsaved_changes()

    def infobar_options(self, *, duration: int = 3000) -> dict[str, Any]:
        return {
            "orient": Qt.Orientation.Horizontal,
            "isClosable": True,
            "position": InfoBarPosition.TOP_RIGHT,
            "duration": duration,
            "parent": self,
        }

    def _refresh_status(self) -> None:
        self.remove_user_btn.setEnabled(self.session.selected_key is not None)
        status = "saving" if self.is_saving else "modified" if self.has_unsaved_changes() else "saved"
        self.status_label.setText(tr("config.status." + status))
        summary = tr("config.errors.count", count=len(self._issues))
        root_messages = dict.fromkeys(issue.message for issue in self._issues if not issue.path)
        if root_messages:
            summary += "\n" + "\n".join(root_messages)
        self.error_summary.setText(self._load_error or summary)
        self.error_summary.setVisible(bool(self._load_error or self._issues))
        self.error_button.setVisible(bool(self._issues))

    def _show_current_issues(self) -> None:
        key = self.session.selected_key
        form = self.global_form if key is None else self.user_detail_card
        form.show_issues(tuple(issue for issue in self._issues if issue.user_key == key))

    def _focus_next_issue(self) -> None:
        if self._issues:
            self.focus_issue(self._issues[self._issue_index % len(self._issues)])

    def focus_issue(self, issue: ValidationIssue) -> None:
        if issue.user_key is None:
            self.select_globals()
            form = self.global_form
        else:
            self.select_user(issue.user_key)
            form = self.user_detail_card
        form.focus_field(issue.path)
        if issue in self._issues:
            self._issue_index = self._issues.index(issue) + 1

    def focus_save_error(self, result: SaveResult) -> None:
        if result.issues:
            self.focus_issue(result.issues[0])

    def request_save(self, callback: Callable[[SaveResult], None] | None = None, *, show_message: bool = True) -> None:
        if self.is_saving or self._load_error:
            message = self._load_error or tr("config.save.busy")
            result = SaveResult((ValidationIssue(None, (), message),))
            if show_message:
                InfoBar.error(tr("config.save.failed.title"), message, **self.infobar_options(duration=-1))
            self.save_finished.emit(result)
            if callback:
                callback(result)
            return
        self._callback = callback
        self._show_save_message = show_message
        self._thread = _SaveThread(self.session.snapshot(), self.config_file, self.templates_dir, self)
        self._thread.finished.connect(self._finish_save)
        self.editing_host.setEnabled(False)
        HelpHintButton.close_tip()
        self._refresh_status()
        self._thread.start()

    @Slot()
    def _finish_save(self) -> None:
        thread = self._thread
        if thread is None:
            return
        thread.wait()
        result = thread.result or SaveResult((ValidationIssue(None, (), tr("config.save.unexpected_failure")),))
        self._thread = None
        thread.deleteLater()
        callback, self._callback = self._callback, None
        self.editing_host.setEnabled(True)
        self._issues = result.issues
        self._issue_index = 0
        if result.success:
            self.session.accept_saved(thread.snapshot)
        self.global_form.bind(self.session.globals)
        if self.session.selected_key is not None:
            self.select_user(self.session.selected_key)
        else:
            self.select_globals()
        self._refresh_users()
        self._refresh_status()
        if result.success:
            self.config_saved.emit()
            if self._show_save_message:
                InfoBar.success(
                    tr("config.save.success.title"),
                    tr("config.save.success.content", path=self.config_file),
                    **self.infobar_options(),
                )
                if self.session.globals[("language",)] != lang.get_language():
                    InfoBar.info(
                        tr("config.language.change_pending.title"),
                        tr("config.language.change_pending.content"),
                        **self.infobar_options(),
                    )
        elif self._show_save_message:
            InfoBar.error(tr("config.save.failed.title"), result.error or "", **self.infobar_options(duration=-1))
            self.focus_save_error(result)
        self.save_finished.emit(result)
        if callback:
            callback(result)

    @Slot()
    def finish_pending_save(self) -> None:
        if self._loader is not None:
            self._finish_load()
        if self._thread is not None:
            self._thread.wait()
            self._finish_save()

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if self.is_saving:
            event.ignore()
        else:
            super().closeEvent(event)
