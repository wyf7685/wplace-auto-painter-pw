from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Literal
lazy from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, Slot
lazy from qfluentwidgets import InfoBar

from app.i18n import LocalizedText, tr, tr_lazy
lazy from app.log import logger
lazy from app.wplace.album import AlbumConfig, is_album_active
lazy from app.wplace.album.feedback import Feedback, FeedbackStats
lazy from app.wplace.album.progress import AlbumProgress, UserRunSnapshot

from .config import SaveIntent, SaveResult
from .config.validation import ValidationIssue
from .runtime import RunMode, RunRequest
from .signals import TypedSignal
lazy from .album.feedback import FeedbackAction
lazy from .album.persistence import AlbumFiles, AlbumPreferences
lazy from .shell import MainWindow
lazy from .widgets import ConfirmDialog


class ConfigurationCoordinator(QObject):
    """Preflight all requested settings before committing users, globals and finally the album."""

    _loaded = TypedSignal["AlbumConfig | None", "AlbumPreferences | None", bool, "dict[str, AlbumProgress] | None"]()
    _written = TypedSignal[bool]()
    _feedback_stats = TypedSignal["FeedbackStats"]()
    _feedback_done = TypedSignal["FeedbackStats", LocalizedText | None, bool]()

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self.window = window
        self.editor = window.config_editor
        self.page = window.album_editor
        self.files = AlbumFiles(self.editor.users_file.parent)
        self._busy = False
        self._closed = False
        self._load_failed = False
        self._saved_accounts: dict[str, str] | None = None
        self._history: dict[str, AlbumProgress] = {}
        self._missing = False
        self._error: LocalizedText | None = None
        self.feedback: Feedback | None = None
        self._feedback_busy = False
        # Only the serial executor reads or updates this snapshot, including on startup.
        self._preferences = AlbumPreferences()
        self._guide_dismissed_local = False
        self._pending: Callable[[bool], None] | None = None
        self._executor: ThreadPoolExecutor | None = None
        if self.page is not None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="album-config")
            self.feedback = Feedback(self.files.path.parent / "feedback", self._feedback_stats.emit)
            self._feedback_stats.connect(self.page.feedback_card.set_stats)
            self._feedback_done.connect(self._complete_feedback)
            self.page.feedback_card.requested.connect(self._request_feedback)
            self._loaded.connect(self._apply_load)
            self._written.connect(self._complete_write)
            self.editor.accounts_changed.connect(self._accounts_changed)
            self.editor.accounts_reloaded.connect(self._accounts_reloaded)
            self.page.reload_requested.connect(self.reload)
            window.mode_changed.connect(self._save_mode)
            window.album_guide_dismissed.connect(self._dismiss_guide)
            self._lock(True)
            self._executor.submit(self._load, True)

    @property
    def is_busy(self) -> bool:
        return self._closed or self._busy or self._feedback_busy or self.editor.is_busy

    def has_unsaved_changes(self) -> bool:
        return self.editor.has_unsaved_changes() or (self.page is not None and self.page.is_dirty())

    def shutdown(self) -> None:
        self._closed = True
        self._pending = None
        if self._executor is not None:
            self._executor.shutdown(wait=True)
        if self.feedback is not None:
            self.feedback.close()

    def _lock(self, busy: bool) -> None:
        self._busy = busy
        self.window.set_config_busy(busy)
        if self.page is not None:
            self.page.set_busy(busy)

    @Slot(object)
    def _save_mode(self, mode: RunMode) -> None:
        if self._executor is not None and not self._closed:
            self._executor.submit(self._persist, run_mode=mode)

    @Slot()
    def _dismiss_guide(self) -> None:
        self._guide_dismissed_local = True
        if self._executor is not None and not self._closed:
            self._executor.submit(self._persist, guide_dismissed=True)

    def _persist(self, **changes: RunMode | bool) -> bool:
        if changes.get("run_mode", "paint") != "paint":
            changes["guide_dismissed"] = True
        updated = self._preferences.model_copy(update=changes)
        if changes.get("feedback_enabled") is False:
            # A later mode or guide write must not restore revoked consent, even on a failed save.
            self._preferences = updated
        try:
            self.files.save_preferences(updated)
        except Exception:
            logger.exception("Cannot save album GUI preferences")
            return False
        self._preferences = updated
        return True

    @Slot(object, object)
    def _request_feedback(self, action: FeedbackAction, path: Path | None) -> None:
        if self._closed or self._busy or self._feedback_busy or self._executor is None or self.page is None:
            return
        self._feedback_busy = True
        self.page.feedback_card.begin()
        self._executor.submit(self._operate_feedback, action, path)

    def _operate_feedback(self, action: FeedbackAction | Literal["restore"], path: Path | None = None) -> None:
        assert self.feedback is not None
        try:
            result = self._feedback_result(action, path)
        except Exception as exc:
            # This worker also loads the album editor. Never strand it or the pending card on a recorder fault.
            logger.error("Album feedback operation {} failed: {}", action, type(exc).__name__)
            notice = tr_lazy("album.feedback.failed")
            if action == "export" and isinstance(exc, OSError | ValueError):
                notice = tr_lazy("album.feedback.export_failed")
            elif action == "clear":
                notice = tr_lazy("album.feedback.clear_failed")
            if (
                not self.feedback.enabled
                and self._preferences.feedback_enabled
                and not self._persist(feedback_enabled=False)
            ):
                notice = tr_lazy("album.feedback.save_failed")
            result = self.feedback.cached_stats(failed=True), notice, True
        self._feedback_done.emit(*result)

    def _feedback_result(
        self, action: FeedbackAction | Literal["restore"], path: Path | None
    ) -> tuple[FeedbackStats, LocalizedText | None, bool]:
        assert self.feedback is not None
        if action == "export":
            assert path is not None
            return self.feedback.export(path), tr_lazy("album.feedback.exported"), False
        if action == "clear":
            return self.feedback.clear(), tr_lazy("album.feedback.cleared"), False
        if action == "restore":
            return self.feedback.set_enabled(self._preferences.feedback_enabled), None, False
        if action == "disable":
            # Revocation takes effect even when the preferences file is not writable.
            stats = self.feedback.set_enabled(False)
            saved = self._persist(feedback_enabled=False)
        else:
            assert action == "enable"
            stats = self.feedback.set_enabled(True, persist=lambda: self._persist(feedback_enabled=True))
            saved = stats.enabled
        if not saved:
            return stats, tr_lazy("album.feedback.save_failed"), True
        return stats, None, False

    @Slot(object, object, bool)
    def _complete_feedback(self, stats: FeedbackStats, notice: LocalizedText | None, failed: bool) -> None:
        if self._closed:
            return
        assert self.page is not None
        self._feedback_busy = False
        self.page.feedback_card.finish(stats, notice, failed)

    def _load(self, startup: bool) -> None:
        preferences = None
        history = None
        if startup:
            history = self.files.load_snapshots()
            self._preferences = self.files.load_preferences()
            self._operate_feedback("restore")
            preferences = self._preferences
        missing = False
        try:
            config = self.files.load()
        except FileNotFoundError:
            config = AlbumConfig()
            missing = True
        except OSError, ValueError:
            logger.exception("Cannot load album configuration")
            config = None
        self._loaded.emit(config, preferences, missing, history)

    @Slot(object, object, bool, object)
    def _apply_load(
        self,
        config: AlbumConfig | None,
        preferences: AlbumPreferences | None,
        missing: bool,
        history: dict[str, AlbumProgress] | None,
    ) -> None:
        if self._closed:
            return
        assert self.page is not None
        self._load_failed = config is None
        self._missing = missing
        self.page.set_load_failed(self._load_failed)
        if config is None:
            self._set_error(tr_lazy("album.error.read", path=str(self.files.path)))
        else:
            self._set_error(None)
            self.page.set_accounts(self.editor.persisted_accounts())
            self.page.load_config(config)
            self._accounts_changed()
        if history is not None:
            self._history = history
            self._restore_history()
        if preferences is not None:
            dismissed = preferences.guide_dismissed or self._guide_dismissed_local
            if is_album_active():
                self.window.set_mode(preferences.run_mode)
            self.window.set_album_guide_dismissed(dismissed)
        self._lock(False)

    def _history_by_key(self, accounts: dict[str, str]) -> dict[str, AlbumProgress]:
        counts = Counter(accounts.values())
        return {
            key: self._history[name] for key, name in accounts.items() if counts[name] == 1 and name in self._history
        }

    def _show_history(self) -> None:
        if self.page is not None and self._saved_accounts is not None:
            self.page.set_history(self._history_by_key(self._saved_accounts))

    def _restore_history(self) -> None:
        # Users and snapshots load independently. Only a successful users load can establish orphans.
        if self._saved_accounts is None:
            return
        if self._history:
            names = set(self._saved_accounts.values())
            if not self._history.keys() <= names:
                self._replace_history({name: album for name, album in self._history.items() if name in names})
                return
        self._show_history()

    def _replace_history(self, history: dict[str, AlbumProgress]) -> None:
        assert self._executor is not None
        # Replace rather than mutate: the serial writer owns each previous mapping until it drains.
        self._history = history
        self._executor.submit(self.files.save_snapshots, history)
        self._show_history()

    @Slot(object)
    def record_album_progress(self, snapshot: UserRunSnapshot) -> None:
        if self._closed:
            return
        name = snapshot.identifier
        previous = self._history.get(name)
        if snapshot.album_cycle_completed and snapshot.album is not None:
            self._replace_history({**self._history, name: snapshot.album})
        elif previous is not None and (
            snapshot.album_status == "not_joined"
            or (
                snapshot.album_user_id is not None
                and previous.user_id is not None
                and snapshot.album_user_id != previous.user_id
            )
        ):
            self._replace_history({key: value for key, value in self._history.items() if key != name})

    @Slot()
    def _accounts_changed(self) -> None:
        if self.page is None or not self.editor.accounts_ready:
            return
        self.page.set_accounts(self.editor.accounts())
        saved = self.editor.persisted_accounts()
        previous = self._saved_accounts
        if previous == saved:
            return
        self._saved_accounts = saved
        if previous is None:
            self._restore_history()
            return
        if self._history:
            # A commit preserves draft keys, including simultaneous renames and swaps.
            by_key = self._history_by_key(previous)
            remapped = {name: by_key[key] for key, name in saved.items() if key in by_key}
            if remapped != self._history:
                self._replace_history(remapped)
                return
        self._show_history()

    @Slot()
    def _accounts_reloaded(self) -> None:
        if self.page is not None:
            # Reload discards unsaved renames and can assign an old key to a different account.
            self.page.set_accounts(self._saved_accounts or {})
            self.page.rebind_accounts(self.editor.persisted_accounts())
            self._saved_accounts = None

    @Slot()
    def reload(self) -> None:
        if self.is_busy or self.page is None or self._executor is None:
            return
        self._lock(True)
        if self.page.is_dirty() and not ConfirmDialog.ask(
            self.window, tr("album.action.reload"), tr("album.action.discard")
        ):
            self._lock(False)
            return
        self._executor.submit(self._load, False)

    def retranslate(self) -> None:
        if self.page is not None and self._error is not None:
            self.page.set_error(self._error.resolve())

    def _set_error(self, error: LocalizedText | None) -> None:
        self._error = error
        if self.page is not None:
            self.page.set_error(error.resolve() if error else "")

    def _failure(self, error: LocalizedText, saved: SaveResult | None = None) -> SaveResult:
        self._set_error(error)
        self.window.goto_album_page()
        return SaveResult((ValidationIssue(None, ("album",), error),), saved.saved_scopes if saved else frozenset())

    def request_start(self, callback: Callable[[SaveResult, RunRequest | None], None], *, once: bool) -> None:
        mode = "album_once" if once else self.window.run_mode
        if mode != "paint" and not is_album_active():
            callback(self._failure(tr_lazy("album.error.inactive")), None)
            return
        scope: SaveIntent = "album_start" if mode in ("album", "album_once") else "start"

        def ready(result: SaveResult, config: AlbumConfig | None) -> None:
            if result.success and mode != "paint" and not is_album_active():
                result = self._failure(tr_lazy("album.error.inactive"), result)
            callback(result, RunRequest(mode=mode, album=config) if result.success else None)

        self._save(scope, mode != "paint", ready)

    def request_save(self, callback: Callable[[SaveResult], None], *, album_only: bool) -> None:
        include = album_only or (self.page is not None and self.page.is_dirty())
        self._save("album" if album_only else "all", include, lambda result, _: callback(result))

    def _save(
        self,
        scope: Literal["album", "all", "start", "album_start"],
        include: bool,
        callback: Callable[[SaveResult, AlbumConfig | None], None],
    ) -> None:
        starting = scope in ("start", "album_start")
        config = None
        write = False
        if include:
            assert self.page is not None
            if self._load_failed:
                callback(self._failure(tr_lazy("album.error.read", path=str(self.files.path))), None)
                return
            try:
                config = self.page.config()
            except ValueError:
                callback(self._failure(tr_lazy("album.error.invalid")), None)
                return
            if scope == "album" and config.users is not None:
                saved = self.editor.persisted_accounts()
                current = self.editor.accounts()
                if any(saved.get(key) != name for key, name in current.items() if name in config.users):
                    callback(self._failure(tr_lazy("album.error.accounts")), None)
                    return
            write = scope == "album" or self.page.is_dirty() or self._missing
            self._set_error(None)

        self._lock(True)

        def done(result: SaveResult) -> None:
            self._lock(False)
            callback(result, config)

        def saved(result: SaveResult) -> None:
            if not result.success or not write:
                done(result)
                return
            assert self._executor is not None
            assert config is not None
            self.editor.setEnabled(False)

            def written(success: bool) -> None:
                self.editor.setEnabled(True)
                if not success:
                    done(self._failure(tr_lazy("album.error.write", path=str(self.files.path)), result))
                    return
                assert self.page is not None
                self._missing = False
                self.page.mark_saved()
                if not starting:
                    InfoBar.success(
                        tr("config.save.success.title"),
                        tr("config.save.success.content", path=str(self.files.path)),
                        parent=self.window,
                    )
                done(result)

            self._pending = written
            self._executor.submit(self._write, config)

        if scope == "album":
            saved(SaveResult())
        else:
            self.editor.request_save(saved, show_message=not starting, scope=scope)

    def _write(self, config: AlbumConfig) -> None:
        try:
            self.files.save(config)
        except OSError:
            logger.exception("Cannot save album configuration")
            self._written.emit(False)
        else:
            self._written.emit(True)

    @Slot(bool)
    def _complete_write(self, success: bool) -> None:
        pending, self._pending = self._pending, None
        if pending is not None:
            pending(success)
