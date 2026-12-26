from collections.abc import Callable
from pathlib import Path
from typing import Literal
lazy from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, Signal, Slot
lazy from qfluentwidgets import InfoBar

from app.i18n import LocalizedText, tr, tr_lazy
lazy from app.log import logger
lazy from app.wplace.album import AlbumConfig, is_album_active
lazy from app.wplace.album.feedback import Feedback, FeedbackStats

from .config import SaveIntent, SaveResult
from .config.validation import ValidationIssue
from .runtime import RunMode, RunRequest
lazy from .album.persistence import AlbumFiles, AlbumPreferences
lazy from .shell import MainWindow
lazy from .widgets import ConfirmDialog


class ConfigurationCoordinator(QObject):
    """Preflight all requested settings before committing users, globals and finally the album."""

    _loaded = Signal(object, object, bool)
    _written = Signal(bool)
    _feedback_stats = Signal(object)
    _feedback_done = Signal(object, object, bool)

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self.window = window
        self.editor = window.config_editor
        self.page = window.album_editor
        self.files = AlbumFiles(self.editor.users_file.parent)
        self._busy = False
        self._closed = False
        self._load_failed = False
        self._saved_accounts: dict[str, str] = {}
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

    @Slot(str)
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
        try:
            self.files.save_preferences(updated)
        except OSError:
            logger.exception("Cannot save album GUI preferences")
            # Never let a later mode/guide write restore revoked consent or grant a failed opt-in.
            if changes.get("feedback_enabled") is False:
                self._preferences = updated
            return False
        self._preferences = updated
        return True

    @Slot(str, object)
    def _request_feedback(self, action: str, path: Path | None) -> None:
        if self._closed or self._busy or self._feedback_busy or self._executor is None or self.page is None:
            return
        self._feedback_busy = True
        self.page.feedback_card.begin()
        self._executor.submit(self._operate_feedback, action, path)

    def _operate_feedback(self, action: str, path: Path | None = None) -> None:
        assert self.feedback is not None
        try:
            result = self._feedback_result(action, path)
        except Exception as exc:
            # This worker also loads the album editor. Never strand it or the pending card on a recorder fault.
            logger.error("Album feedback operation {} failed: {}", action, type(exc).__name__)
            result = self.feedback.cached_stats(failed=True), tr_lazy("album.feedback.failed"), True
        self._feedback_done.emit(*result)

    def _feedback_result(self, action: str, path: Path | None) -> tuple[FeedbackStats, LocalizedText | None, bool]:
        assert self.feedback is not None
        notice = None
        failed = False
        try:
            if action == "export":
                assert path is not None
                stats = self.feedback.export(path)
                notice = tr_lazy("album.feedback.exported")
            elif action == "clear":
                stats = self.feedback.clear()
                notice = tr_lazy("album.feedback.cleared")
            elif action == "restore":
                stats = self.feedback.set_enabled(self._preferences.feedback_enabled)
            elif action == "disable":
                # Revocation takes effect even when the preferences file is not writable.
                stats = self.feedback.set_enabled(False)
                if not self._persist(feedback_enabled=False):
                    failed = True
                    notice = tr_lazy("album.feedback.save_failed")
            else:
                assert action == "enable"
                if self._persist(feedback_enabled=True):
                    stats = self.feedback.set_enabled(True)
                else:
                    stats = self.feedback.set_enabled(False)
                    failed = True
                    notice = tr_lazy("album.feedback.save_failed")
        except OSError, ValueError:
            failed = True
            stats = self.feedback.stats()
            if action == "export":
                notice = tr_lazy("album.feedback.export_failed")
            elif action == "clear":
                notice = tr_lazy("album.feedback.clear_failed")
            else:
                notice = tr_lazy("album.feedback.failed")
            if not stats.enabled and self._preferences.feedback_enabled and not self._persist(feedback_enabled=False):
                notice = tr_lazy("album.feedback.save_failed")
        return stats, notice, failed

    @Slot(object, object, bool)
    def _complete_feedback(self, stats: FeedbackStats, notice: LocalizedText | None, failed: bool) -> None:
        if self._closed:
            return
        assert self.page is not None
        self._feedback_busy = False
        self.page.feedback_card.finish(stats, notice, failed)

    def _load(self, startup: bool) -> None:
        preferences = None
        if startup:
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
        self._loaded.emit(config, preferences, missing)

    @Slot(object, object, bool)
    def _apply_load(self, config: AlbumConfig | None, preferences: AlbumPreferences | None, missing: bool) -> None:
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
        if preferences is not None:
            dismissed = preferences.guide_dismissed or self._guide_dismissed_local
            if is_album_active():
                self.window.set_mode(preferences.run_mode)
            self.window.set_album_guide_dismissed(dismissed)
        self._lock(False)

    @Slot()
    def _accounts_changed(self) -> None:
        if self.page is not None and self.editor.accounts_ready:
            self._saved_accounts = self.editor.persisted_accounts()
            self.page.set_accounts(self.editor.accounts())

    @Slot()
    def _accounts_reloaded(self) -> None:
        if self.page is not None:
            # Reload discards unsaved renames and can assign an old key to a different account.
            self.page.set_accounts(self._saved_accounts)
            self.page.rebind_accounts(self.editor.persisted_accounts())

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
