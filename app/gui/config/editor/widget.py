from collections.abc import Callable
from pathlib import Path
from typing import Any, override

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QSplitter, QStackedWidget, QVBoxLayout, QWidget
from qfluentwidgets import InfoBar, InfoBarPosition

from app.const import GLOBAL_CONFIG_FILE, TEMPLATES_DIR, USERS_CONFIG_FILE
from app.i18n import lang, tr
from app.schemas.fields import FieldPath, RawValue

from ...signals import TypedSignal, slot
from ...theme import ThemeContext, bind_theme
from ...widgets import ConfirmDialog, retranslate_all
from ..fields import GLOBAL_FIELD_GROUPS
from ..forms import ConfigForm, UserDetailCard
from ..help_hint import HelpHintButton
from ..persistence import SaveIntent, SaveRequest, SaveResult
from ..sections import SECTIONS, Section
from ..validation import ValidationIssue
from .banners import ErrorBanner, RuntimeLockBanner
from .header import EditorHeader, EditorStatus
from .issues import IssueTracker
from .operations import EditorOperations
from .sidebar import NavigationSidebar
from .workers import ConfigLoadThread


class ConfigEditorWidget(QWidget):
    """Own one editing session and its background load/save operations."""

    global_config_saved = TypedSignal[str]()
    global_config_reloaded = TypedSignal[str]()
    accounts_changed = Signal()
    accounts_reloaded = Signal()
    save_finished = TypedSignal[SaveResult]()

    def __init__(
        self, *, global_file: Path | None = None, users_file: Path | None = None, templates_dir: Path | None = None
    ) -> None:
        super().__init__()
        self.global_file = GLOBAL_CONFIG_FILE if global_file is None else global_file
        self.users_file = USERS_CONFIG_FILE if users_file is None else users_file
        self.templates_dir = TEMPLATES_DIR if templates_dir is None else templates_dir
        self._issue_tracker = IssueTracker()
        self._operations = EditorOperations(self)
        self.session = self._operations.session
        self._accounts_ready = False
        self._operations.started.connect(self._operation_started)
        self._operations.loaded.connect(self._finish_load)
        self._operations.saved.connect(self._finish_save)
        self._operations.credentials_synced.connect(self._refresh_credentials)
        self._build_layout()
        bind_theme(self)
        self._operations.load(SECTIONS, startup=True)
        if app := QApplication.instance():
            app.aboutToQuit.connect(self.shutdown)

    @property
    def is_busy(self) -> bool:
        return self._operations.busy

    def run_modal[T](self, action: Callable[[], T]) -> T | None:
        return self._operations.run_modal(action)

    @property
    def issues(self) -> tuple[ValidationIssue, ...]:
        return self._issue_tracker.issues

    @property
    def accounts_ready(self) -> bool:
        """Whether the users section has loaded successfully at least once."""
        return self._accounts_ready

    def accounts(self) -> dict[str, str]:
        """Return stable draft keys mapped to normalized current identifiers."""
        return self.session.accounts()

    def persisted_accounts(self) -> dict[str, str]:
        """Return stable draft keys mapped to normalized saved identifiers when available."""
        if not self._accounts_ready:
            return {}
        return self.session.persisted_accounts()

    def _build_layout(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        self._header = EditorHeader(self)
        self.title_label = self._header.title_label
        self.status_label = self._header.status_label
        self.save_global_button = self._header.save_global_button
        self.reload_global_button = self._header.reload_global_button
        self.save_users_button = self._header.save_users_button
        self.reload_users_button = self._header.reload_users_button
        self._header.save_requested.connect(lambda section: self.request_save(scope=section))
        self._header.reload_requested.connect(self.reload_from_disk)
        root.addWidget(self._header)

        self._runtime_banner = RuntimeLockBanner()
        self.runtime_hint = self._runtime_banner.label
        root.addWidget(self._runtime_banner)

        self._banner = ErrorBanner()
        self.error_summary = self._banner.label
        self.error_button = self._banner.button
        self.error_button.clicked.connect(self._focus_next_issue)
        root.addWidget(self._banner)

        self.editing_host = QSplitter(Qt.Orientation.Horizontal)
        self.editing_host.setObjectName("configSplitter")
        self.editing_host.setChildrenCollapsible(False)
        self.editing_host.setHandleWidth(12)

        self._sidebar = NavigationSidebar(self)
        self.global_button = self._sidebar.global_button
        self.users_list = self._sidebar.users_list
        self.add_user_btn = self._sidebar.add_user_btn
        self.remove_user_btn = self._sidebar.remove_user_btn
        self._sidebar.globals_selected.connect(self.select_globals)
        self._sidebar.user_selected.connect(self.select_user)
        self._sidebar.add_user_requested.connect(self._add_user)
        self._sidebar.remove_user_requested.connect(self._remove_user)
        self.editing_host.addWidget(self._sidebar)

        self.global_form = ConfigForm(GLOBAL_FIELD_GROUPS)
        self.user_detail_card = UserDetailCard(self.templates_dir, self._operations)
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

    def retranslate(self) -> None:
        HelpHintButton.close_tip()
        retranslate_all(
            self._header,
            self._sidebar,
            self._runtime_banner,
            self.global_form,
            self.user_detail_card,
        )
        self._refresh_feedback()

    def _refresh_feedback(self) -> None:
        self._refresh_users()
        self._show_current_issues()
        self._refresh_status()

    def _refresh_after_global_change(self, notify: Callable[[str], None], language: RawValue) -> None:
        assert isinstance(language, str)
        previous_language = lang.get_language()
        notify(language)
        # A synchronous retranslation already refreshed the list, errors and status.
        if lang.get_language() == previous_language:
            self._refresh_feedback()

    def _apply_theme(self, theme: ThemeContext) -> None:
        handle_hover = theme.choose("rgba(0, 0, 0, 0.12)", "rgba(255, 255, 255, 0.14)")
        self.editing_host.setStyleSheet(
            "QSplitter#configSplitter::handle { background: transparent; margin: 12px 4px; border-radius: 2px; }"
            f"QSplitter#configSplitter::handle:hover {{ background: {handle_hover}; }}"
        )

    def reload_from_disk(self, section: Section) -> None:
        if not isinstance(section, Section):
            raise TypeError("Reload requires a Section")
        if self.is_busy:
            return
        dirty = self.session.has_global_changes() if section is Section.GLOBAL else self.session.has_users_changes()
        if dirty and not self._operations.run_modal(
            lambda: ConfirmDialog.ask(
                self.window(),
                tr(section.reload_tr_key()),
                tr(section.reload_confirm_tr_key()),
            )
        ):
            return
        self._operations.load((section,), startup=False)

    def _operation_started(self) -> None:
        self.editing_host.setEnabled(False)
        HelpHintButton.close_tip()
        self._refresh_status()

    def _finish_load(self, loader: ConfigLoadThread) -> None:
        loaded = tuple(loader.loaded)
        users_loaded = Section.USERS in loaded
        if Section.GLOBAL in loaded:
            self.global_form.bind(self.session.globals)
        if users_loaded:
            self._accounts_ready = True
        self._issue_tracker.replace_sections(loaded, loader.issues)
        self.editing_host.setEnabled(True)
        globals_enabled = Section.GLOBAL not in self._operations.load_errors
        users_enabled = Section.USERS not in self._operations.load_errors
        self.global_form.setEnabled(globals_enabled)
        self.user_detail_card.setEnabled(users_enabled)
        self._sidebar.set_sections_enabled(globals_enabled=globals_enabled, users_enabled=users_enabled)
        if not loader.startup and not users_loaded:
            if Section.GLOBAL in loaded and not loader.issues:
                self._refresh_after_global_change(self.global_config_reloaded.emit, self.session.globals[("language",)])
            else:
                self._refresh_feedback()
        elif self.session.selected_key is not None and users_enabled:
            self.select_user(self.session.selected_key)
        else:
            self.select_globals()
        self.user_detail_card.release_unused_images()
        if users_loaded:
            if not loader.startup:
                self.accounts_reloaded.emit()
            self.accounts_changed.emit()

    def _refresh_users(self) -> None:
        self._sidebar.refresh(self.session.users, self.session.selected_key, self._issue_tracker.error_counts())

    def select_globals(self) -> None:
        HelpHintButton.close_tip()
        self.session.selected_key = None
        self._sidebar.set_global_selected(True)
        self._refresh_users()
        self.global_form.bind(self.session.globals)
        self.details.setCurrentWidget(self.global_form)
        self._show_current_issues()
        self._refresh_status()

    def select_user(self, key: str) -> None:
        HelpHintButton.close_tip()
        user = self.session.get_user(key)
        self.session.selected_key = key
        self._sidebar.set_global_selected(False)
        self._refresh_users()
        self.user_detail_card.bind_user(user)
        self.details.setCurrentWidget(self.user_detail_card)
        self._show_current_issues()
        self._refresh_status()

    def _user_field_blurred(self, path: FieldPath) -> None:
        if self.session.selected_key is not None:
            self._validate_field(self.session.selected_key, path)

    def _validate_field(self, key: str | None, path: FieldPath) -> None:
        if self.is_busy:
            return
        if self._issue_tracker.validate_field(self.session, key, path):
            if key is None:
                self._sidebar.set_global_error_count(self._issue_tracker.global_error_count())
            else:
                self._refresh_users()
            self._show_current_issues()
            self._refresh_status()

    def _user_field_changed(self, path: FieldPath, value: RawValue) -> None:
        if self.session.selected_key is not None:
            if self._operations.runtime_active and path[0] in {"identifier", "credentials"}:
                current = self.session.get_user(self.session.selected_key)
                self.user_detail_card.adapters[path].set_value(current.fields[path])
                return
            self._field_changed(self.session.selected_key, path, value)
            if path == ("_template_source",):
                self.user_detail_card.release_unused_images()

    def _field_changed(self, key: str | None, path: FieldPath, value: RawValue) -> None:
        previous = None
        identifier_changed = False
        if key is not None:
            current = self.session.get_user(key).fields
            if path == ("identifier",):
                identifier_changed = current.get(path) != value
            if self.issues and path == ("auto_purchase",):
                previous = current[path]
        self.session.set_value(key, path, value)
        had_issues = bool(self.issues)
        changed = self._issue_tracker.apply_field_edit(self.session, key, path, previous, value)
        if changed or path == ("identifier",):
            self._refresh_users()
        if had_issues:
            self._show_current_issues()
        self._refresh_status()
        if identifier_changed:
            self.accounts_changed.emit()

    def _add_user(self) -> None:
        user = self.session.add_user()
        self.select_user(user.key)
        self.accounts_changed.emit()

    def _remove_user(self) -> None:
        key = self.session.selected_key
        if key is None:
            return
        identifier = self.session.get_user(key).fields[("identifier",)]
        if not self._operations.run_modal(
            lambda: ConfirmDialog.ask(
                self.window(),
                tr("config.user.remove_confirm.title"),
                tr("config.user.remove_confirm.content", identifier=identifier),
                yes_text=tr("config.user.remove"),
            )
        ):
            return
        self.session.remove_user(key)
        self.user_detail_card.release_unused_images()
        self._issue_tracker.remove_user(self.session, key)
        if self.session.selected_key is not None:
            self.select_user(self.session.selected_key)
        else:
            self.select_globals()
        self.accounts_changed.emit()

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
        if self._operations.runtime_active == active:
            return
        self._operations.set_runtime_active(active)
        self._runtime_banner.setVisible(active)
        self.user_detail_card.set_account_locked(active)
        self._refresh_status()

    def _refresh_credentials(self) -> None:
        if self.session.selected_key is not None:
            current = self.session.get_user(self.session.selected_key)
            for name in ("token", "cf_clearance"):
                path = ("credentials", name)
                self.user_detail_card.adapters[path].set_value(current.fields[path])

    def _refresh_status(self) -> None:
        users_locked = Section.USERS in self._operations.load_errors
        editable = not self._operations.runtime_active and not users_locked
        self._sidebar.set_mutations_enabled(
            can_add=editable, can_remove=editable and self.session.selected_key is not None
        )
        # Modal actions block competing requests without starting a save worker.
        working = self._operations.worker_active
        self._header.set_actions_enabled(
            saving=working,
            global_locked=Section.GLOBAL in self._operations.load_errors,
            users_locked=users_locked,
        )
        field_count = self._issue_tracker.field_error_count()
        if working:
            status = EditorStatus.SAVING
        elif self.has_unsaved_changes():
            status = EditorStatus.MODIFIED_INVALID if field_count else EditorStatus.MODIFIED
        else:
            status = EditorStatus.SAVED_INVALID if field_count else EditorStatus.SAVED
        self._header.set_status(status)
        messages = [error.resolve() for error in self._operations.load_errors.values()]
        if self.issues:
            messages.append(tr("config.errors.count", count=len(self.issues)))
            messages.extend(self._issue_tracker.general_messages())
        self.error_summary.setText("\n".join(messages))
        self._banner.setVisible(bool(messages))
        self.error_button.setText(tr("config.errors.next" if field_count > 1 else "config.errors.locate"))
        self.error_button.setVisible(field_count > 0)
        self.error_button.setEnabled(not working)

    def _show_current_issues(self) -> None:
        key = self.session.selected_key
        form = self.global_form if key is None else self.user_detail_card
        form.show_issues(self._issue_tracker.for_user(key))

    def _focus_next_issue(self) -> None:
        if issue := self._issue_tracker.next_field_issue():
            self.focus_issue(issue)

    def focus_issue(self, issue: ValidationIssue) -> None:
        if issue.user_key is None:
            self.select_globals()
            form = self.global_form
        else:
            self.select_user(issue.user_key)
            form = self.user_detail_card
        form.focus_field(issue.path)
        self._issue_tracker.mark_focused(issue)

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
        self._operations.save(scope, callback, show_message=show_message)

    def _finish_save(
        self, request: SaveRequest | None, result: SaveResult, show_message: bool, language: RawValue
    ) -> None:
        if request is None:
            if show_message:
                InfoBar.error(
                    tr("config.save.failed.title"), result.issues[0].message, **self.infobar_options(duration=-1)
                )
            self.save_finished.emit(result)
            return
        self.editing_host.setEnabled(True)
        if Section.GLOBAL in result.saved_scopes:
            self.global_form.bind(self.session.globals)
        if Section.USERS in result.saved_scopes and self.session.selected_key is not None:
            self.user_detail_card.bind_user(self.session.get_user(self.session.selected_key))
        self.user_detail_card.release_unused_images()
        self._issue_tracker.replace_sections(request.check, result.issues)
        if Section.GLOBAL in result.saved_scopes:
            self._refresh_after_global_change(self.global_config_saved.emit, language)
        else:
            self._refresh_feedback()
        if result.success:
            if show_message and result.saved_scopes:
                paths = [
                    str(self.global_file if section is Section.GLOBAL else self.users_file)
                    for section in SECTIONS
                    if section in result.saved_scopes
                ]
                InfoBar.success(
                    tr("config.save.success.title"),
                    tr("config.save.success.content", path=", ".join(paths)),
                    **self.infobar_options(),
                )
        elif show_message:
            first = result.issues[0]
            detail = tr("config.errors.count", count=len(result.issues)) if first.path else first.message
            InfoBar.error(
                tr("config.save.failed.title"), detail, **self.infobar_options(duration=5000 if first.path else -1)
            )
            self.focus_save_error(result)
        if Section.USERS in result.saved_scopes:
            self.accounts_changed.emit()
        self.save_finished.emit(result)

    @slot
    def shutdown(self) -> None:
        self._operations.shutdown()

    @slot
    def finish_pending_operations(self) -> None:
        self._operations.finish_pending()

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if self.is_busy and not self._operations.closing:
            event.ignore()
        else:
            super().closeEvent(event)
