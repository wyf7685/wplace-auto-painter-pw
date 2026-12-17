import contextlib
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, override

from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtGui import QCloseEvent, QColor, QFont
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QListWidgetItem,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CaptionLabel,
    FluentIcon,
    InfoBar,
    InfoBarPosition,
    ListWidget,
    PrimaryPushButton,
    PushButton,
    SimpleCardWidget,
    SubtitleLabel,
    TransparentPushButton,
    isDarkTheme,
    qconfig,
)

from app.config import UsersConfig, read_global_document, read_users_document
from app.const import GLOBAL_CONFIG_FILE, TEMPLATES_DIR, USERS_CONFIG_FILE
from app.i18n import lang, tr
from app.log import logger
from app.schemas.errors import ValidationErrorCode
from app.schemas.fields import FieldPath, RawValue

from ..dialogs import ConfirmDialog
from .feedback import ErrorBanner, GlobalSettingsButton, RuntimeLockBanner, UserErrorDelegate
from .fields import GLOBAL_FIELD_GROUPS
from .form import ConfigForm
from .help_hint import HelpHintButton
from .persistence import SaveIntent, SaveRequest, SaveResult, save_session
from .session import ConfigEditSession
from .user_detail_card import UserDetailCard
from .validation import ValidationIssue, duplicate_identifier_issues, validate_field, validate_globals, validate_users

type _Section = Literal["global", "users"]
_SECTIONS: tuple[_Section, ...] = ("global", "users")

_STATUS_PILL_STYLES: dict[str, tuple[tuple[str, str], tuple[str, str]]] = {
    # status_group: ((light_fg, light_bg), (dark_fg, dark_bg))
    "saved": (("#4b5563", "rgba(0, 0, 0, 0.045)"), ("#d1d5db", "rgba(255, 255, 255, 0.065)")),
    "modified": (("#92400e", "rgba(245, 158, 11, 0.14)"), ("#fde68a", "rgba(245, 158, 11, 0.18)")),
    "saving": (("#075985", "rgba(14, 165, 233, 0.14)"), ("#bae6fd", "rgba(14, 165, 233, 0.18)")),
    "invalid": (("#912018", "rgba(232, 90, 100, 0.13)"), ("#fecdd3", "rgba(232, 90, 100, 0.18)")),
}


def _unchanged_purchase_issue(issue: ValidationIssue, previous: RawValue, value: RawValue) -> bool:
    if not isinstance(previous, dict) or not isinstance(value, dict) or len(issue.path) != 2:
        return False
    child = issue.path[1]
    mode = value.get("type")
    active = mode == "max_charges" or (mode == "charges" and child == "retain_droplets")
    return active and previous.get(child) == value.get(child)


class _LoadThread(QThread):
    def __init__(self, parent: ConfigEditorWidget, sections: tuple[_Section, ...], *, startup: bool) -> None:
        super().__init__(parent)
        self.global_file = parent.global_file
        self.users_file = parent.users_file
        self.sections = sections
        self.templates_dir = parent.templates_dir
        self.startup = startup
        self.session = ConfigEditSession()
        self.loaded: list[_Section] = []
        self.issues: list[ValidationIssue] = []

    @override
    def run(self) -> None:
        for section in self.sections:
            try:
                if section == "global":
                    self.session.replace_globals(read_global_document(self.global_file))
                    self.issues.extend(validate_globals(self.session).issues)
                else:
                    document = read_users_document(self.users_file, self.templates_dir, startup=self.startup)
                    self.session.replace_users(document)
                    self.issues.extend(validate_users(self.session).issues)
                self.loaded.append(section)
            except Exception:
                logger.exception("Failed to read GUI configuration; section={}", section)


class _SaveThread(QThread):
    def __init__(self, parent: ConfigEditorWidget, request: SaveRequest) -> None:
        super().__init__(parent)
        self.snapshot = parent.session.snapshot(request.check)
        self.request = request
        self.global_file = parent.global_file
        self.users_file = parent.users_file
        self.templates_dir = parent.templates_dir
        self.result: SaveResult | None = None

    @override
    def run(self) -> None:
        try:
            self.result = save_session(
                self.snapshot,
                global_file=self.global_file,
                users_file=self.users_file,
                templates_dir=self.templates_dir,
                request=self.request,
            )
        except Exception:
            logger.exception("Unexpected configuration save failure; scope={}", self.request.intent)
            self.result = SaveResult((ValidationIssue(None, (), tr("config.save.unexpected_failure")),))


class ConfigEditorWidget(QWidget):
    """Own one editing session and its background save operation."""

    config_saved = Signal()
    save_finished = Signal(object)

    def __init__(
        self, *, global_file: Path | None = None, users_file: Path | None = None, templates_dir: Path | None = None
    ) -> None:
        super().__init__()
        self.global_file = GLOBAL_CONFIG_FILE if global_file is None else global_file
        self.users_file = USERS_CONFIG_FILE if users_file is None else users_file
        self.templates_dir = TEMPLATES_DIR if templates_dir is None else templates_dir
        self._thread: _SaveThread | None = None
        self._loader: _LoadThread | None = None
        self._callback: Callable[[SaveResult], None] | None = None
        self._runtime_active = False
        self._sync_pending = False
        self._show_save_message = True
        self._issues: tuple[ValidationIssue, ...] = ()
        self._issue_index = 0
        self._load_errors: dict[_Section, str] = {}
        self._status_group = "saved"
        self.session = ConfigEditSession({"users": []})
        self._build_layout()
        qconfig.themeChanged.connect(self._apply_theme)
        self.destroyed.connect(self._disconnect_theme)
        self._apply_theme()
        self._start_load(_SECTIONS, startup=True)
        if app := QApplication.instance():
            app.aboutToQuit.connect(self.finish_pending_save)

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._apply_theme)

    @property
    def is_saving(self) -> bool:
        # Migration can commit a configuration, so the same action gate must cover both workers.
        return self._thread is not None or self._loader is not None

    def _build_layout(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 2, 0)
        header.setSpacing(8)
        self.title_label = SubtitleLabel(tr("config.title"))

        self._status_pill = QFrame(self)
        self._status_pill.setObjectName("configStatusPill")
        pill_layout = QHBoxLayout(self._status_pill)
        pill_layout.setContentsMargins(10, 3, 10, 3)
        self.status_label = CaptionLabel(self._status_pill)
        status_font = self.status_label.font()
        status_font.setWeight(QFont.Weight.DemiBold)
        self.status_label.setFont(status_font)
        pill_layout.addWidget(self.status_label, alignment=Qt.AlignmentFlag.AlignVCenter)

        header.addWidget(self.title_label, alignment=Qt.AlignmentFlag.AlignVCenter)
        header.addSpacing(4)
        header.addWidget(self._status_pill, alignment=Qt.AlignmentFlag.AlignVCenter)
        header.addStretch(1)

        self.save_global_button = PushButton(FluentIcon.SAVE, tr("config.save.global"))
        self.reload_global_button = TransparentPushButton(FluentIcon.SYNC, tr("config.reload.global"))
        self._header_divider = QFrame(self)
        self._header_divider.setObjectName("configHeaderDivider")
        self._header_divider.setFixedSize(1, 18)
        self.save_users_button = PushButton(FluentIcon.SAVE, tr("config.save.users"))
        self.reload_users_button = TransparentPushButton(FluentIcon.SYNC, tr("config.reload.users"))

        self.save_global_button.clicked.connect(lambda: self.request_save(scope="global"))
        self.save_users_button.clicked.connect(lambda: self.request_save(scope="users"))
        self.reload_global_button.clicked.connect(lambda: self.reload_from_disk("global"))
        self.reload_users_button.clicked.connect(lambda: self.reload_from_disk("users"))

        header.addWidget(self.save_global_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.reload_global_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self._header_divider, alignment=Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.save_users_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.reload_users_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        self._runtime_banner = RuntimeLockBanner(tr("config.runtime.account_locked"))
        self.runtime_hint = self._runtime_banner.label
        root.addWidget(self._runtime_banner)

        self._banner = ErrorBanner()
        self.error_summary = self._banner.summary
        self.error_button = self._banner.button
        self.error_button.clicked.connect(self._focus_next_issue)
        root.addWidget(self._banner)

        self.editing_host = QSplitter(Qt.Orientation.Horizontal)
        self.editing_host.setObjectName("configSplitter")
        self.editing_host.setChildrenCollapsible(False)
        self.editing_host.setHandleWidth(12)

        navigation = SimpleCardWidget()
        navigation.setMinimumWidth(205)
        nav = QVBoxLayout(navigation)
        nav.setContentsMargins(10, 10, 10, 10)
        nav.setSpacing(8)
        self.global_button = GlobalSettingsButton()
        self.global_button.clicked.connect(self.select_globals)
        nav.addWidget(self.global_button)

        self._nav_divider = QFrame(navigation)
        self._nav_divider.setObjectName("configNavDivider")
        self._nav_divider.setFixedHeight(1)
        nav.addWidget(self._nav_divider)

        self._users_section_label = CaptionLabel(tr("config.users.title"), navigation)
        self._users_section_label.setContentsMargins(6, 2, 6, 0)
        self._users_section_label.setTextColor(QColor("#6b7280"), QColor("#9ca3af"))
        section_font = self._users_section_label.font()
        section_font.setWeight(QFont.Weight.DemiBold)
        self._users_section_label.setFont(section_font)
        nav.addWidget(self._users_section_label)

        self.users_list = ListWidget()
        self.users_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.users_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.users_list.setItemDelegate(UserErrorDelegate(self.users_list))
        self.users_list.currentRowChanged.connect(self._on_user_changed)
        nav.addWidget(self.users_list, 1)

        self.add_user_btn = PrimaryPushButton(FluentIcon.ADD, tr("config.user.add"))
        self.remove_user_btn = PushButton(FluentIcon.DELETE, tr("config.user.remove"))
        self.add_user_btn.clicked.connect(self._add_user)
        self.remove_user_btn.clicked.connect(self._remove_user)
        nav.addWidget(self.add_user_btn)
        nav.addWidget(self.remove_user_btn)
        self.editing_host.addWidget(navigation)

        self.global_form = ConfigForm(GLOBAL_FIELD_GROUPS)
        self.user_detail_card = UserDetailCard(self.templates_dir)
        self.global_form.field_changed.connect(lambda path, value: self._field_changed(None, path, value))
        self.user_detail_card.field_changed.connect(self._user_field_changed)
        self.global_form.field_blurred.connect(lambda path: self._validate_field(None, path))
        self.user_detail_card.field_blurred.connect(self._user_field_blurred)
        self.details = QStackedWidget()
        self.details.addWidget(self.global_form)
        self.details.addWidget(self.user_detail_card)
        self.editing_host.addWidget(self.details)
        self.editing_host.setStretchFactor(0, 1)
        self.editing_host.setStretchFactor(1, 4)
        root.addWidget(self.editing_host, 1)

    def _apply_theme(self, *_args: object) -> None:
        dark = isDarkTheme()
        divider_color = "rgba(255, 255, 255, 0.12)" if dark else "rgba(0, 0, 0, 0.10)"
        nav_line = "rgba(255, 255, 255, 0.08)" if dark else "rgba(0, 0, 0, 0.07)"
        handle_hover = "rgba(255, 255, 255, 0.14)" if dark else "rgba(0, 0, 0, 0.12)"
        self._header_divider.setStyleSheet(
            f"QFrame#configHeaderDivider {{ background-color: {divider_color}; border: none; }}"
        )
        self._nav_divider.setStyleSheet(f"QFrame#configNavDivider {{ background-color: {nav_line}; border: none; }}")
        self.editing_host.setStyleSheet(
            "QSplitter#configSplitter::handle { background: transparent; margin: 12px 4px; border-radius: 2px; }"
            f"QSplitter#configSplitter::handle:hover {{ background: {handle_hover}; }}"
        )
        self._apply_status_pill_style()

    def _apply_status_pill_style(self) -> None:
        dark = isDarkTheme()
        light_pair, dark_pair = _STATUS_PILL_STYLES.get(self._status_group, _STATUS_PILL_STYLES["saved"])
        bg = dark_pair[1] if dark else light_pair[1]
        self._status_pill.setStyleSheet(
            f"QFrame#configStatusPill {{ background-color: {bg}; border-radius: 10px; border: none; }}"
        )
        self.status_label.setTextColor(QColor(light_pair[0]), QColor(dark_pair[0]))

    def reload_from_disk(self, section: _Section) -> None:
        if self.is_saving:
            return
        dirty = self.session.has_global_changes() if section == "global" else self.session.has_users_changes()
        if dirty and not ConfirmDialog.ask(
            self.window(),
            tr(f"config.reload.{section}"),
            tr(f"config.reload.confirm.{section}"),
            yes_text=tr("area_editor.ok"),
            no_text=tr("area_editor.cancel"),
            default_yes=False,
        ):
            return
        self._start_load((section,), startup=False)

    def _start_load(self, sections: tuple[_Section, ...], *, startup: bool) -> None:
        self._loader = _LoadThread(self, sections, startup=startup)
        self.editing_host.setEnabled(False)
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
        loaded = tuple(loader.loaded)
        self.session.adopt_loaded(loader.session, loaded)
        for section in loader.sections:
            if section in loaded:
                self._load_errors.pop(section, None)
            else:
                path = self.global_file if section == "global" else self.users_file
                self._load_errors[section] = tr("config.load.read_failed", path=path)
        if "global" in loaded:
            self.global_form.bind(self.session.globals)
        self._retain_other_issues(loaded)
        self._issues = tuple(loader.issues) + self._issues
        self.editing_host.setEnabled(True)
        self.global_form.setEnabled("global" not in self._load_errors)
        self.global_button.setEnabled("global" not in self._load_errors)
        for widget in (self.users_list, self.user_detail_card):
            widget.setEnabled("users" not in self._load_errors)
        if not loader.startup and "users" not in loaded:
            self._refresh_users()
            self._show_current_issues()
            self._refresh_status()
        elif self.session.selected_key is not None and "users" not in self._load_errors:
            self.select_user(self.session.selected_key)
        else:
            self.select_globals()

    def _retain_other_issues(self, sections: tuple[_Section, ...]) -> None:
        self._issues = tuple(
            issue
            for issue in self._issues
            if issue.path and ("global" if issue.user_key is None else "users") not in sections
        )
        self._issue_index = 0

    def _refresh_users(self) -> None:
        self.users_list.blockSignals(True)
        try:
            self.users_list.clear()
            error_counts = Counter(issue.user_key for issue in self._issues if issue.path)
            self.global_button.set_error_count(error_counts[None])
            self.global_button.set_selected(self.session.selected_key is None)
            for user in self.session.users:
                identifier = str(user.fields[("identifier",)] or tr("config.user.unnamed"))
                item = QListWidgetItem(identifier)
                if count := error_counts[user.key]:
                    summary = tr("config.errors.count", count=count)
                    item.setData(Qt.ItemDataRole.UserRole, count)
                    item.setToolTip(summary)
                    item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, summary)
                self.users_list.addItem(item)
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
        self.global_button.set_selected(True)
        self._refresh_users()
        self.global_form.bind(self.session.globals)
        self.details.setCurrentWidget(self.global_form)
        self._show_current_issues()
        self._refresh_status()

    def select_user(self, key: str) -> None:
        HelpHintButton.close_tip()
        user = self.session.get_user(key)
        self.session.selected_key = key
        self.global_button.set_selected(False)
        self._refresh_users()
        self.user_detail_card.bind(user.fields)
        self.details.setCurrentWidget(self.user_detail_card)
        self._show_current_issues()
        self._refresh_status()

    def _on_user_changed(self, row: int) -> None:
        if 0 <= row < len(self.session.users):
            self.select_user(self.session.users[row].key)

    def _user_field_blurred(self, path: FieldPath) -> None:
        if self.session.selected_key is not None:
            self._validate_field(self.session.selected_key, path)

    def _validate_field(self, key: str | None, path: FieldPath) -> None:
        if self.is_saving:
            return
        issues = validate_field(self.session, key, path, self._issues)
        if issues != self._issues:
            self._issues = issues
            self._issue_index = 0
            if key is None:
                self.global_button.set_error_count(
                    sum(issue.user_key is None and bool(issue.path) for issue in self._issues)
                )
            else:
                self._refresh_users()
            self._show_current_issues()
            self._refresh_status()

    def _user_field_changed(self, path: FieldPath, value: RawValue) -> None:
        if self.session.selected_key is not None:
            if self._runtime_active and path[0] in {"identifier", "credentials"}:
                current = self.session.get_user(self.session.selected_key)
                self.user_detail_card.adapters[path].set_value(current.fields[path])
                return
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
                or (
                    issue.path[: len(path)] != path
                    and not (path == ("_template_source",) and issue.code == "area_no_overlap")
                )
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
        duplicate = ValidationErrorCode.IDENTIFIER_DUPLICATE
        if any(issue.code is duplicate for issue in self._issues):
            self._issues = tuple(issue for issue in self._issues if issue.code is not duplicate)
            self._issues += duplicate_identifier_issues(self.session)
            self._issue_index = 0

    def _add_user(self) -> None:
        user = self.session.add_user()
        self.select_user(user.key)

    def _remove_user(self) -> None:
        key = self.session.selected_key
        if key is None:
            return
        identifier = self.session.get_user(key).fields[("identifier",)]
        if not ConfirmDialog.ask(
            self.window(),
            tr("config.user.remove_confirm.title"),
            tr("config.user.remove_confirm.content", identifier=identifier),
            yes_text=tr("config.user.remove"),
            no_text=tr("area_editor.cancel"),
            default_yes=False,
        ):
            return
        self.session.remove_user(key)
        self._issues = tuple(issue for issue in self._issues if issue.user_key != key)
        self._refresh_identifier_issues()
        if self.session.selected_key is not None:
            self.select_user(self.session.selected_key)
        else:
            self.select_globals()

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

    def set_runtime_active(self, active: bool) -> None:
        if self._runtime_active == active:
            return
        self._runtime_active = active
        # A pending worker may still apply an older snapshot before editing resumes.
        self._sync_pending = not active
        self._runtime_banner.setVisible(active)
        self.user_detail_card.set_account_locked(active)
        self._refresh_status()

    def _refresh_status(self) -> None:
        if self._sync_pending and not self.is_saving:
            self._sync_pending = False
            self.session.sync_credentials(UsersConfig.committed_credentials(self.users_file))
            if self.session.selected_key is not None:
                current = self.session.get_user(self.session.selected_key)
                for name in ("token", "cf_clearance"):
                    path = ("credentials", name)
                    self.user_detail_card.adapters[path].set_value(current.fields[path])
        editable = not self._runtime_active and "users" not in self._load_errors
        self.add_user_btn.setEnabled(editable)
        self.remove_user_btn.setEnabled(editable and self.session.selected_key is not None)
        self.save_global_button.setEnabled(not self.is_saving and "global" not in self._load_errors)
        self.save_users_button.setEnabled(not self.is_saving and "users" not in self._load_errors)
        self.reload_global_button.setEnabled(not self.is_saving)
        self.reload_users_button.setEnabled(not self.is_saving)
        base_status = "saving" if self.is_saving else "modified" if self.has_unsaved_changes() else "saved"
        status = base_status
        field_count = sum(bool(issue.path) for issue in self._issues)
        if field_count and not self.is_saving:
            status += "_invalid"
            self._status_group = "invalid"
        else:
            self._status_group = base_status
        self.status_label.setText(tr("config.status." + status))
        self._apply_status_pill_style()
        messages = list(self._load_errors.values())
        if self._issues:
            messages.append(tr("config.errors.count", count=len(self._issues)))
            messages.extend(dict.fromkeys(issue.message for issue in self._issues if not issue.path))
        self.error_summary.setText("\n".join(messages))
        self._banner.setVisible(bool(messages))
        self.error_button.setText(tr("config.errors.next" if field_count > 1 else "config.errors.locate"))
        self.error_button.setVisible(field_count > 0)
        self.error_button.setEnabled(not self.is_saving)

    def _show_current_issues(self) -> None:
        key = self.session.selected_key
        form = self.global_form if key is None else self.user_detail_card
        form.show_issues(tuple(issue for issue in self._issues if issue.user_key == key))

    def _focus_next_issue(self) -> None:
        for offset in range(len(self._issues)):
            issue = self._issues[(self._issue_index + offset) % len(self._issues)]
            if issue.path:
                self.focus_issue(issue)
                return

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

    def request_save(
        self,
        callback: Callable[[SaveResult], None] | None = None,
        *,
        show_message: bool = True,
        scope: SaveIntent = "all",
    ) -> None:
        request = SaveRequest.resolve(self.session, scope, runtime_active=self._runtime_active)
        message = (
            tr("config.save.busy")
            if self.is_saving
            else next((self._load_errors[key] for key in request.check if key in self._load_errors), None)
        )
        if message:
            result = SaveResult((ValidationIssue(None, (), message),))
            if show_message:
                InfoBar.error(tr("config.save.failed.title"), message, **self.infobar_options(duration=-1))
            self.save_finished.emit(result)
            if callback:
                callback(result)
            return
        self._callback = callback
        self._show_save_message = show_message
        self._thread = _SaveThread(self, request)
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
        if "global" in result.saved_scopes:
            self.session.accept_saved_globals(thread.snapshot)
            self.global_form.bind(self.session.globals)
        if "users" in result.saved_scopes:
            self.session.accept_saved_users(thread.snapshot)
            if self.session.selected_key is not None:
                self.user_detail_card.bind(self.session.get_user(self.session.selected_key).fields)
        self._retain_other_issues(thread.request.check)
        self._issues = result.issues + self._issues
        self._refresh_users()
        self._show_current_issues()
        self._refresh_status()
        if result.saved_scopes:
            self.config_saved.emit()
        if result.success:
            if self._show_save_message and result.saved_scopes:
                paths = [
                    str(self.global_file if section == "global" else self.users_file)
                    for section in _SECTIONS
                    if section in result.saved_scopes
                ]
                InfoBar.success(
                    tr("config.save.success.title"),
                    tr("config.save.success.content", path=", ".join(paths)),
                    **self.infobar_options(),
                )
                if "global" in result.saved_scopes and self.session.globals[("language",)] != lang.get_language():
                    InfoBar.info(
                        tr("config.language.change_pending.title"),
                        tr("config.language.change_pending.content"),
                        **self.infobar_options(),
                    )
        elif self._show_save_message:
            first = result.issues[0]
            detail = tr("config.errors.count", count=len(result.issues)) if first.path else first.message
            InfoBar.error(
                tr("config.save.failed.title"), detail, **self.infobar_options(duration=5000 if first.path else -1)
            )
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
