import threading
from typing import Literal
lazy from collections.abc import Callable

from PySide6.QtCore import QObject, Signal, Slot

lazy from app.const import INSTALL_DIR, IS_FROZEN
lazy from app.i18n import tr
lazy from app.log import logger
lazy from app.update import PreparedUpdate, UpdateInfo
lazy from app.update.model import MigrationPendingError, UpdatePathError
lazy from app.update.service import UpdateService
lazy from app.version import get_version_display

type UpdateState = Literal[
    "idle",
    "unsupported",
    "checking",
    "current",
    "available",
    "downloading",
    "ready",
    "applying",
    "error",
]
type UpdateStateTuple = tuple[UpdateState, str, str, str]


def _error_detail(exc: Exception) -> str:
    if isinstance(exc, MigrationPendingError):
        return tr("update.error.migration_pending")
    if isinstance(exc, UpdatePathError):
        return tr("update.error.no_path")
    return str(exc)


class GuiUpdateController(QObject):
    state_changed = Signal(str, str, str, str)
    _operation_finished = Signal(str, object)
    installed_notes_loaded = Signal(str, str, str, bool)
    installed_notes_failed = Signal(str, str, bool)
    _installed_notes_finished = Signal(str, str, str, bool, object)
    progress_changed = Signal(int, int)
    error_occurred = Signal(str)
    restart_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._state: UpdateState = "idle" if IS_FROZEN else "unsupported"
        self._info: UpdateInfo | None = None
        self._prepared: PreparedUpdate | None = None
        self._service: UpdateService | None = None
        self._thread: threading.Thread | None = None
        self._notes_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._operation_finished.connect(self._finish_operation)
        self._installed_notes_finished.connect(self._finish_installed_notes)

    @staticmethod
    def cleanup_old_helpers() -> None:
        UpdateService.cleanup_old_helpers()

    @property
    def state(self) -> UpdateState:
        return self._state

    @property
    def version(self) -> str:
        return self._info.manifest.version if self._info else ""

    @property
    def release_notes(self) -> str:
        return self._info.release_notes if self._info else ""

    @property
    def latest_version(self) -> str:
        return self._info.latest_version if self._info else ""

    @property
    def release_url(self) -> str:
        return self._info.release_url if self._info else ""

    def emit_current_state(self) -> None:
        self.state_changed.emit(self._state, self.version, self.release_notes, self.latest_version)

    def check(self, *, notify_errors: bool) -> None:
        if not IS_FROZEN:
            self._set_state("unsupported")
            return
        self._start_operation(
            "update-check", "checking", lambda: self._check_worker(notify_errors), notify_errors=notify_errors
        )

    def download(self) -> None:
        info = self._info
        if info is None:
            self.check(notify_errors=True)
            return
        self._start_operation("update-download", "downloading", lambda: self._download_worker(info))

    def install(self) -> None:
        if self._state != "ready":
            return
        prepared = self._prepared
        service = self._service
        if prepared is None or service is None:
            logger.error(
                "Cannot install GUI update: prepared update or service is unavailable; state={}, "
                "target_version={!r}, has_prepared_update={}, has_service={}, install_dir={!s}",
                self._state,
                self.version,
                prepared is not None,
                service is not None,
                INSTALL_DIR,
            )
            self._set_state("error")
            self.error_occurred.emit(tr("update.error.not_prepared"))
            return

        self._start_operation("update-install", "applying", lambda: self._install_worker(service, prepared))

    def _install_worker(self, service: UpdateService, prepared: PreparedUpdate) -> None:
        try:
            service.launch_helper(prepared)
        except Exception as exc:
            logger.opt(exception=exc).error(
                "Failed to launch update helper; state={}, current_version={}, target_version={}, "
                "install_dir={!s}, archive_path={!s}, payload_dir={!s}, executable={!r}",
                self._state,
                get_version_display(),
                prepared.info.manifest.version,
                INSTALL_DIR,
                prepared.archive_path,
                prepared.payload_dir,
                prepared.package_manifest.executable,
            )
            self._operation_finished.emit("error", _error_detail(exc))
            return
        self._operation_finished.emit("applying", None)

    def _start_operation(
        self, name: str, state: UpdateState, target: Callable[[], None], *, notify_errors: bool = True
    ) -> None:
        # Reserve through Qt delivery, not just until the worker returns. Signals can reenter this method.
        with self._lock:
            if self._thread is not None or self._state == "applying":
                return
            thread = threading.Thread(target=target, name=name, daemon=True)
            self._thread = thread
        self._set_state(state)
        try:
            thread.start()
        except RuntimeError as exc:
            logger.exception("Cannot start GUI update worker; operation={}", name)
            self._finish_operation("error", str(exc) if notify_errors else None)

    @Slot(str, object)
    def _finish_operation(self, state: UpdateState, detail: str | None) -> None:
        with self._lock:
            self._thread = None
        if state == "applying":
            self.restart_requested.emit()
            return
        self._set_state(state)
        if detail is not None:
            self.error_occurred.emit(detail)

    def _check_worker(self, notify_errors: bool) -> None:
        try:
            service = UpdateService()
            info = service.check()
        except Exception as exc:
            logger.opt(exception=exc).error(
                "GUI update check failed; state={}, current_version={}, install_dir={!s}, notify_errors={}, thread={}",
                self._state,
                get_version_display(),
                INSTALL_DIR,
                notify_errors,
                threading.current_thread().name,
            )
            self._operation_finished.emit("error", _error_detail(exc) if notify_errors else None)
            return

        self._service = service
        self._info = info
        self._prepared = None
        self._operation_finished.emit("available" if info else "current", None)

    def _download_worker(self, info: UpdateInfo) -> None:
        try:
            service = self._service or UpdateService()
            prepared = service.prepare(info, self.progress_changed.emit)
        except Exception as exc:
            logger.opt(exception=exc).error(
                "GUI update download failed; state={}, target_version={}, release_tag={}, asset_name={!r}, "
                "expected_size={}, expected_sha256={}, install_dir={!s}, thread={}",
                self._state,
                info.manifest.version,
                info.manifest.tag,
                info.asset.name,
                info.asset.size,
                info.asset.sha256,
                INSTALL_DIR,
                threading.current_thread().name,
            )
            self._operation_finished.emit("error", _error_detail(exc))
            return

        self._service = service
        self._prepared = prepared
        self._operation_finished.emit("ready", None)

    def _set_state(self, state: UpdateState) -> None:
        self._state = state
        self.emit_current_state()

    def fetch_installed_release_notes(
        self, version: str, *, auto_open: bool = False, notify_errors: bool = False
    ) -> None:
        if not version:
            return
        with self._lock:
            if self._notes_thread is not None:
                return
            thread = threading.Thread(
                target=lambda: self._installed_notes_worker(version, auto_open, notify_errors),
                name="release-notes-fetch",
                daemon=True,
            )
            self._notes_thread = thread
        try:
            thread.start()
        except RuntimeError as exc:
            logger.exception("Cannot start release notes worker; version={}", version)
            self._finish_installed_notes(version, "", "", notify_errors, str(exc))

    def _installed_notes_worker(self, version: str, auto_open: bool, notify_errors: bool) -> None:
        try:
            notes, url = UpdateService().fetch_release_notes(version)
        except Exception as exc:
            logger.opt(exception=exc).warning(
                "Failed to fetch installed version release notes; version={}, notify_errors={}",
                version,
                notify_errors,
            )
            self._installed_notes_finished.emit(version, "", "", notify_errors, _error_detail(exc))
            return
        self._installed_notes_finished.emit(version, notes, url, auto_open, None)

    @Slot(str, str, str, bool, object)
    def _finish_installed_notes(self, version: str, notes: str, url: str, flag: bool, detail: str | None) -> None:
        with self._lock:
            self._notes_thread = None
        if detail is not None:
            self.installed_notes_failed.emit(version, detail, flag)
            return
        if url or notes:
            self.installed_notes_loaded.emit(version, notes, url, flag)
