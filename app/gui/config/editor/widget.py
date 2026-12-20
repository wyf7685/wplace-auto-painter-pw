import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, override

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QSplitter, QStackedWidget, QVBoxLayout, QWidget
from qfluentwidgets import InfoBar, InfoBarPosition, isDarkTheme, qconfig

from app.config import UsersConfig
from app.const import GLOBAL_CONFIG_FILE, TEMPLATES_DIR, USERS_CONFIG_FILE
from app.i18n import LocalizedText, lang, tr, tr_lazy
from app.schemas.fields import FieldPath, RawValue

from ...dialogs import ConfirmDialog
from ...retranslation import retranslate_all
from ..feedback import ErrorBanner, RuntimeLockBanner
from ..fields import GLOBAL_FIELD_GROUPS
from ..form import ConfigForm
from ..help_hint import HelpHintButton
from ..persistence import SECTIONS, SaveIntent, SaveRequest, SaveResult, Section
from ..session import ConfigEditSession
from ..user_detail_card import UserDetailCard
from ..validation import ValidationIssue
from .header import EditorHeader
from .issues import IssueTracker
from .sidebar import NavigationSidebar
from .workers import ConfigLoadThread, ConfigSaveThread


class ConfigEditorWidget(QWidget):
    """Own one editing session and its background load/save operations."""

    config_saved = Signal()
    global_config_saved = Signal()
    language_committed = Signal(str)
    save_finished = Signal(object)

    def __init__(
        self, *, global_file: Path | None = None, users_file: Path | None = None, templates_dir: Path | None = None
    ) -> None:
        super().__init__()
        self.global_file = GLOBAL_CONFIG_FILE if global_file is None else global_file
        self.users_file = USERS_CONFIG_FILE if users_file is None else users_file
        self.templates_dir = TEMPLATES_DIR if templates_dir is None else templates_dir
        self._thread: ConfigSaveThread | None = None
        self._loader: ConfigLoadThread | None = None
        self._callback: Callable[[SaveResult], None] | None = None
        self._runtime_active = False
        self._sync_pending = False
        self._show_save_message = True
        self._issue_tracker = IssueTracker()
        self._load_errors: dict[Section, LocalizedText] = {}
        self.session = ConfigEditSession({"users": []})
        self._build_layout()
        qconfig.themeChanged.connect(self._apply_theme)
        self.destroyed.connect(self._disconnect_theme)
        self._apply_theme()
        self._start_load(SECTIONS, startup=True)
        if app := QApplication.instance():
            app.aboutToQuit.connect(self.finish_pending_save)

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._apply_theme)

    @property
    def is_saving(self) -> bool:
        # Migration can commit a configuration, so the same action gate must cover both workers.
        return self._thread is not None or self._loader is not None

    @property
    def issues(self) -> tuple[ValidationIssue, ...]:
        return self._issue_tracker.issues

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
        self._header.save_requested.connect(self._on_header_save)
        self._header.reload_requested.connect(self._on_header_reload)
        root.addWidget(self._header)

        self._runtime_banner = RuntimeLockBanner()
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

    def _refresh_after_commit(self, language: RawValue = None) -> None:
        if language is not None:
            previous = lang.get_language()
            self.language_committed.emit(language)
            # The controller synchronously retranslates the entire window on a language change.
            if lang.get_language() != previous:
                return
        self._refresh_feedback()

    def _apply_theme(self, *_args: object) -> None:
        handle_hover = "rgba(255, 255, 255, 0.14)" if isDarkTheme() else "rgba(0, 0, 0, 0.12)"
        self.editing_host.setStyleSheet(
            "QSplitter#configSplitter::handle { background: transparent; margin: 12px 4px; border-radius: 2px; }"
            f"QSplitter#configSplitter::handle:hover {{ background: {handle_hover}; }}"
        )

    def _on_header_save(self, section: str) -> None:
        if section in ("global", "users"):
            self.request_save(scope=section)

    def _on_header_reload(self, section: str) -> None:
        if section in ("global", "users"):
            self.reload_from_disk(section)

    def reload_from_disk(self, section: Section) -> None:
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

    def _start_load(self, sections: tuple[Section, ...], *, startup: bool) -> None:
        self._loader = ConfigLoadThread(
            global_file=self.global_file,
            users_file=self.users_file,
            templates_dir=self.templates_dir,
            sections=sections,
            startup=startup,
            parent=self,
        )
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
        self._sync_committed_credentials_if_ready()
        for section in loader.sections:
            if section in loaded:
                self._load_errors.pop(section, None)
            else:
                path = self.global_file if section == "global" else self.users_file
                self._load_errors[section] = tr_lazy("config.load.read_failed", path=str(path))
        if "global" in loaded:
            self.global_form.bind(self.session.globals)
        self._issue_tracker.replace_sections(loaded, loader.issues)
        self.editing_host.setEnabled(True)
        globals_enabled = "global" not in self._load_errors
        users_enabled = "users" not in self._load_errors
        self.global_form.setEnabled(globals_enabled)
        self.user_detail_card.setEnabled(users_enabled)
        self._sidebar.set_sections_enabled(globals_enabled=globals_enabled, users_enabled=users_enabled)
        if not loader.startup and "users" not in loaded:
            language = self.session.globals[("language",)] if "global" in loaded and not loader.issues else None
            self._refresh_after_commit(language)
        elif self.session.selected_key is not None and users_enabled:
            self.select_user(self.session.selected_key)
        else:
            self.select_globals()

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
        self.user_detail_card.bind(user.fields)
        self.details.setCurrentWidget(self.user_detail_card)
        self._show_current_issues()
        self._refresh_status()

    def _user_field_blurred(self, path: FieldPath) -> None:
        if self.session.selected_key is not None:
            self._validate_field(self.session.selected_key, path)

    def _validate_field(self, key: str | None, path: FieldPath) -> None:
        if self.is_saving:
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
            if self._runtime_active and path[0] in {"identifier", "credentials"}:
                current = self.session.get_user(self.session.selected_key)
                self.user_detail_card.adapters[path].set_value(current.fields[path])
                return
            self._field_changed(self.session.selected_key, path, value)

    def _field_changed(self, key: str | None, path: FieldPath, value: RawValue) -> None:
        previous = None
        if self.issues and key is not None and path == ("auto_purchase",):
            previous = self.session.get_user(key).fields[path]
        self.session.set_value(key, path, value)
        had_issues = bool(self.issues)
        changed = self._issue_tracker.apply_field_edit(self.session, key, path, previous, value)
        if changed or path == ("identifier",):
            self._refresh_users()
        if had_issues:
            self._show_current_issues()
        self._refresh_status()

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
        self._issue_tracker.remove_user(self.session, key)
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
        self._sync_committed_credentials_if_ready()
        self._refresh_status()

    def _sync_committed_credentials_if_ready(self) -> None:
        if not self._sync_pending or self.is_saving:
            return
        self._sync_pending = False
        self.session.sync_credentials(UsersConfig.committed_credentials(self.users_file))
        if self.session.selected_key is not None:
            current = self.session.get_user(self.session.selected_key)
            for name in ("token", "cf_clearance"):
                path = ("credentials", name)
                self.user_detail_card.adapters[path].set_value(current.fields[path])

    def _refresh_status(self) -> None:
        editable = not self._runtime_active and "users" not in self._load_errors
        self._sidebar.set_mutations_enabled(
            can_add=editable, can_remove=editable and self.session.selected_key is not None
        )
        self._header.set_actions_enabled(
            saving=self.is_saving,
            global_locked="global" in self._load_errors,
            users_locked="users" in self._load_errors,
        )
        base_status = "saving" if self.is_saving else "modified" if self.has_unsaved_changes() else "saved"
        field_count = self._issue_tracker.field_error_count()
        if field_count and not self.is_saving:
            status = base_status + "_invalid"
            status_group = "invalid"
        else:
            status = base_status
            status_group = base_status
        self._header.set_status(status, status_group)
        messages = [error.resolve() for error in self._load_errors.values()]
        if self.issues:
            messages.append(tr("config.errors.count", count=len(self.issues)))
            messages.extend(self._issue_tracker.general_messages())
        self.error_summary.setText("\n".join(messages))
        self._banner.setVisible(bool(messages))
        self.error_button.setText(tr("config.errors.next" if field_count > 1 else "config.errors.locate"))
        self.error_button.setVisible(field_count > 0)
        self.error_button.setEnabled(not self.is_saving)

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
        request = SaveRequest.resolve(self.session, scope, runtime_active=self._runtime_active)
        message = (
            tr_lazy("config.save.busy")
            if self.is_saving
            else next((self._load_errors[key] for key in request.check if key in self._load_errors), None)
        )
        if message:
            result = SaveResult((ValidationIssue(None, (), message),))
            if show_message:
                InfoBar.error(tr("config.save.failed.title"), message.resolve(), **self.infobar_options(duration=-1))
            self.save_finished.emit(result)
            if callback:
                callback(result)
            return
        self._callback = callback
        self._show_save_message = show_message
        self._thread = ConfigSaveThread(
            self.session.snapshot(request.check),
            request,
            global_file=self.global_file,
            users_file=self.users_file,
            templates_dir=self.templates_dir,
            parent=self,
        )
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
        result = thread.result or SaveResult((ValidationIssue(None, (), tr_lazy("config.save.unexpected_failure")),))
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
        self._sync_committed_credentials_if_ready()
        self._issue_tracker.replace_sections(thread.request.check, result.issues)
        language = thread.snapshot.globals[("language",)] if "global" in result.saved_scopes else None
        self._refresh_after_commit(language)
        if "global" in result.saved_scopes:
            self.global_config_saved.emit()
        if result.saved_scopes:
            self.config_saved.emit()
        if result.success:
            if self._show_save_message and result.saved_scopes:
                paths = [
                    str(self.global_file if section == "global" else self.users_file)
                    for section in SECTIONS
                    if section in result.saved_scopes
                ]
                InfoBar.success(
                    tr("config.save.success.title"),
                    tr("config.save.success.content", path=", ".join(paths)),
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
