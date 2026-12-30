from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from PySide6.QtCore import QObject, Signal

from app.config import UsersConfig
from app.i18n import LocalizedText, tr_lazy
from app.schemas.fields import RawValue

from ...signals import TypedSignal, slot
from ..persistence import SaveIntent, SaveRequest, SaveResult
from ..sections import Section
from ..session import ConfigEditSession
from ..validation import ValidationIssue
from .workers import ConfigLoadThread, ConfigSaveThread


class EditorPaths(Protocol):
    global_file: Path
    users_file: Path
    templates_dir: Path


class EditorOperations(QObject):
    started = Signal()
    loaded = TypedSignal[ConfigLoadThread]()
    saved = TypedSignal[SaveRequest | None, SaveResult, bool, RawValue]()
    credentials_synced = Signal()

    def __init__(self, paths: EditorPaths) -> None:
        super().__init__()
        self._paths = paths
        self.session = ConfigEditSession()
        self.load_errors: dict[Section, LocalizedText] = {}
        self.runtime_active = False
        self._sync_pending = False
        self._modal_active = False
        self._closing = False
        self._worker: ConfigLoadThread | ConfigSaveThread | None = None
        self._callback: Callable[[SaveResult], None] | None = None
        self._show_message = True

    @property
    def worker_active(self) -> bool:
        return self._worker is not None

    @property
    def busy(self) -> bool:
        return self._closing or self._modal_active or self.worker_active

    @property
    def closing(self) -> bool:
        return self._closing

    def run_modal[T](self, action: Callable[[], T]) -> T | None:
        if self.busy:
            return None
        self._modal_active = True
        try:
            result = action()
        finally:
            self._modal_active = False
            self._sync_credentials()
        return None if self._closing else result

    @slot
    def shutdown(self) -> None:
        # Drain disk writes without dispatching a start or install after the event loop exits.
        self._closing = True
        self._callback = None
        self.finish_pending()

    def set_runtime_active(self, active: bool) -> None:
        self.runtime_active = active
        # A pending worker may still apply an older snapshot before editing resumes.
        self._sync_pending = not active
        self._sync_credentials()

    def _sync_credentials(self) -> None:
        if self._sync_pending and not self.busy:
            self._sync_pending = False
            self.session.sync_credentials(UsersConfig.committed_credentials(self._paths.users_file))
            self.credentials_synced.emit()

    def load(self, sections: tuple[Section, ...], *, startup: bool) -> None:
        if self.busy:
            return
        self._start(
            ConfigLoadThread(
                global_file=self._paths.global_file,
                users_file=self._paths.users_file,
                templates_dir=self._paths.templates_dir,
                sections=sections,
                startup=startup,
                parent=self,
            )
        )

    def save(self, scope: SaveIntent, callback: Callable[[SaveResult], None] | None, *, show_message: bool) -> None:
        request = SaveRequest.resolve(self.session, scope, runtime_active=self.runtime_active)
        message = (
            tr_lazy("config.save.busy")
            if self.busy
            else next((self.load_errors[key] for key in request.check if key in self.load_errors), None)
        )
        if message:
            result = SaveResult((ValidationIssue(None, (), message),))
            self.saved.emit(None, result, show_message, None)
            if callback:
                callback(result)
            return
        self._callback = callback
        self._show_message = show_message
        self._start(
            ConfigSaveThread(
                self.session.snapshot(request.check),
                request,
                global_file=self._paths.global_file,
                users_file=self._paths.users_file,
                templates_dir=self._paths.templates_dir,
                parent=self,
            )
        )

    def _start(self, worker: ConfigLoadThread | ConfigSaveThread) -> None:
        self._worker = worker
        worker.finished.connect(self._finished)
        self.started.emit()
        worker.start()

    @slot
    def _finished(self) -> None:
        # A synchronous drain can leave the old worker's completion queued.
        if self.sender() is self._worker:
            self.finish_pending()

    def finish_pending(self) -> None:
        worker = self._worker
        if worker is None:
            return
        worker.wait()
        self._worker = None
        worker.deleteLater()
        if self._closing:
            return
        if isinstance(worker, ConfigLoadThread):
            self.session.adopt_loaded(worker.session, tuple(worker.loaded))
            for section in worker.sections:
                if section in worker.loaded:
                    self.load_errors.pop(section, None)
                else:
                    path = self._paths.global_file if section is Section.GLOBAL else self._paths.users_file
                    self.load_errors[section] = tr_lazy("config.load.read_failed", path=str(path))
            self._sync_credentials()
            self.loaded.emit(worker)
            return

        result = worker.result or SaveResult((ValidationIssue(None, (), tr_lazy("config.save.unexpected_failure")),))
        callback, self._callback = self._callback, None
        show_message = self._show_message
        language = None
        if Section.GLOBAL in result.saved_scopes:
            self.session.accept_saved_globals(worker.snapshot)
            language = worker.snapshot.globals[("language",)]
        if Section.USERS in result.saved_scopes:
            self.session.accept_saved_users(worker.snapshot)
        self._sync_credentials()
        self.saved.emit(worker.request, result, show_message, language)
        if callback and not self._closing:
            callback(result)
