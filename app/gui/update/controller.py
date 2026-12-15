import re
import threading
from dataclasses import dataclass
lazy from collections.abc import Callable, Generator

from PySide6.QtCore import QObject, Signal, Slot

lazy from app.const import INSTALL_DIR, IS_FROZEN
lazy from app.i18n import tr
lazy from app.log import logger
lazy from app.update import PreparedUpdate, UpdateError, UpdateInfo
lazy from app.update.model import MigrationPendingError, UpdatePathError
lazy from app.update.release import check_release, release_notes
lazy from app.update.service import UpdateService
lazy from app.utils.func import redact_url_credentials
lazy from app.version import UNKNOWN_VERSION, get_build_info, get_version_display

lazy from .model import UpdateSnapshot, UpdateState
lazy from .network import Download, Metadata, create_manager

_SIGNED_URL_QUERY = re.compile(r"(https?://[^\s?]+)\?[^\s]+", re.IGNORECASE)


def _safe_message(message: str) -> str:
    return _SIGNED_URL_QUERY.sub(r"\1", redact_url_credentials(message))


def _log_exception(exc: Exception) -> Exception:
    # Keep the original traceback without rendering credentials from the exception chain.
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        message = str(current)
        if _safe_message(message) != message:
            return RuntimeError(f"{type(exc).__name__}: {_error_detail(exc)}").with_traceback(exc.__traceback__)
        current = current.__cause__ or current.__context__
    return exc


def _error_detail(exc: Exception) -> str:
    if isinstance(exc, MigrationPendingError):
        return tr("update.error.migration_pending")
    if isinstance(exc, UpdatePathError):
        return tr("update.error.no_path")
    return _safe_message(str(exc))


@dataclass(frozen=True, slots=True)
class _CheckReady:
    workflow: Generator[str, bytes, UpdateInfo | None]
    notify_errors: bool


@dataclass(frozen=True, slots=True)
class _Downloaded:
    service: UpdateService
    prepared: PreparedUpdate


@dataclass(frozen=True, slots=True)
class _Failed:
    detail: str | None


type _Result = _CheckReady | _Downloaded | _Failed | None


class GuiUpdateController(QObject):
    state_changed = Signal(object)
    _operation_finished = Signal(object)
    installed_notes_loaded = Signal(str, str, str)
    installed_notes_failed = Signal(str, str)
    progress_changed = Signal(int, int)
    error_occurred = Signal(str)
    restart_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._state: UpdateState = "idle" if IS_FROZEN else "unsupported"
        self._info: UpdateInfo | None = None
        self._prepared: PreparedUpdate | None = None
        self._service: UpdateService | None = None
        # Only the serialized operation worker (or close after join) owns staging cleanup.
        self._owned_update: PreparedUpdate | None = None
        self._closing = threading.Event()
        self._thread: threading.Thread | None = None
        self._manager = create_manager(self)
        self._check: Metadata | None = None
        self._notes: Metadata | None = None
        self._download: Download | None = None
        self._operation_finished.connect(self._finish_operation)

    @staticmethod
    def cleanup_old_helpers() -> None:
        UpdateService.cleanup_old_helpers()

    @property
    def state(self) -> UpdateState:
        return self._state

    @property
    def snapshot(self) -> UpdateSnapshot:
        info = self._info
        if info is None:
            return UpdateSnapshot(self._state)
        return UpdateSnapshot(
            self._state,
            version=info.manifest.version,
            release_notes=info.release_notes,
            latest_version=info.latest_version,
            release_url=info.release_url,
        )

    def close(self) -> None:
        # The instance lock must outlive every worker that can write to data/updates.
        self._closing.set()
        for transfer in (self._check, self._notes, self._download):
            if transfer is not None:
                transfer.cancel()
        self._check = self._notes = self._download = None
        if self._thread is not None:
            self._thread.join()
        self._discard_staged()

    def _discard_staged(self) -> None:
        if self._owned_update is not None:
            UpdateService.discard(self._owned_update)
            self._owned_update = None

    def emit_current_state(self) -> None:
        self.state_changed.emit(self.snapshot)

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
        if self._busy():
            return
        transfer = Download(self._manager, info.asset_url)
        self._download = transfer
        self._start_operation("update-download", "downloading", lambda: self._download_worker(info, transfer))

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
                self.snapshot.version,
                prepared is not None,
                service is not None,
                INSTALL_DIR,
            )
            self._set_state("error")
            self.error_occurred.emit(tr("update.error.not_prepared"))
            return

        if self._notes is not None:
            self._notes.cancel()
            self._notes = None
        self._start_operation("update-install", "applying", lambda: self._install_worker(service, prepared))

    def _install_worker(self, service: UpdateService, prepared: PreparedUpdate) -> _Failed | None:
        try:
            if self._closing.is_set():
                return _Failed(None)
            service.launch_helper(prepared)
            self._owned_update = None
        except Exception as exc:
            logger.opt(exception=_log_exception(exc)).error(
                "Failed to launch update helper; state={}, current_version={}, target_version={}, "
                "install_dir={!s}, archive_path={!s}, payload_dir={!s}, executable={!r}",
                "applying",
                get_version_display(),
                prepared.info.manifest.version,
                INSTALL_DIR,
                prepared.archive_path,
                prepared.payload_dir,
                prepared.package_manifest.executable,
            )
            return _Failed(_error_detail(exc))
        return None

    def _busy(self) -> bool:
        return (
            self._closing.is_set() or self._thread is not None or self._check is not None or self._state == "applying"
        )

    def _start_operation(
        self, name: str, state: UpdateState, target: Callable[[], _Result], *, notify_errors: bool = True
    ) -> None:
        if self._busy():
            return

        def run() -> None:
            self._operation_finished.emit(target())

        thread = threading.Thread(target=run, name=name, daemon=True)
        self._thread = thread
        self._set_state(state)
        try:
            thread.start()
        except RuntimeError as exc:
            logger.exception("Cannot start GUI update worker; operation={}", name)
            self._finish_operation(_Failed(_error_detail(exc) if notify_errors else None))

    @Slot(object)
    def _finish_operation(self, result: _Result) -> None:
        self._thread = None
        if self._closing.is_set():
            return
        if self._download is not None:
            self._download.cancel()
            self._download = None
        if isinstance(result, _CheckReady):
            self._check = Metadata(self._manager, result.workflow)
            self._check.completed.connect(lambda value: self._finish_check(value, result.notify_errors))
            self._check.run()
        elif isinstance(result, _Downloaded):
            self._service = result.service
            self._prepared = result.prepared
            self._set_state("ready")
        elif isinstance(result, _Failed):
            self._set_state("error")
            if result.detail is not None:
                self.error_occurred.emit(result.detail)
        else:
            self.restart_requested.emit()

    def _check_worker(self, notify_errors: bool) -> _CheckReady | _Failed:
        try:
            self._discard_staged()
            local = get_build_info()
            if local is None or local.version == UNKNOWN_VERSION:
                raise UpdateError("Local build metadata is unavailable")
            return _CheckReady(check_release(local), notify_errors)
        except Exception as exc:
            logger.opt(exception=_log_exception(exc)).error(
                "GUI update check failed; state={}, current_version={}, install_dir={!s}, notify_errors={}, thread={}",
                "checking",
                get_version_display(),
                INSTALL_DIR,
                notify_errors,
                threading.current_thread().name,
            )
            return _Failed(_error_detail(exc) if notify_errors else None)

    def _finish_check(self, result: UpdateInfo | Exception | None, notify_errors: bool) -> None:
        self._check = None
        if isinstance(result, Exception):
            logger.opt(exception=_log_exception(result)).error("GUI update check failed")
            self._finish_operation(_Failed(_error_detail(result) if notify_errors else None))
            return
        self._service = None
        self._info = result
        self._prepared = None
        self._set_state("available" if result is not None else "current")

    def _report_progress(self, downloaded: int, total: int) -> None:
        if self._closing.is_set():
            raise InterruptedError("Application is closing")
        self.progress_changed.emit(downloaded, total)

    def _download_worker(self, info: UpdateInfo, transfer: Download) -> _Downloaded | _Failed:
        try:
            self._discard_staged()
            service = UpdateService()
            prepared = service.prepare(info, transfer.chunks(), self._report_progress)
            self._owned_update = prepared
        except Exception as exc:
            if self._closing.is_set() and isinstance(exc, InterruptedError):
                return _Failed(None)
            logger.opt(exception=_log_exception(exc)).error(
                "GUI update download failed; state={}, target_version={}, release_tag={}, asset_name={!r}, "
                "expected_size={}, expected_sha256={}, install_dir={!s}, thread={}",
                "downloading",
                info.manifest.version,
                info.manifest.tag,
                info.asset.name,
                info.asset.size,
                info.asset.sha256,
                INSTALL_DIR,
                threading.current_thread().name,
            )
            return _Failed(_error_detail(exc))
        return _Downloaded(service, prepared)

    def _set_state(self, state: UpdateState) -> None:
        self._state = state
        self.emit_current_state()

    def fetch_installed_release_notes(self, version: str) -> None:
        if self._closing.is_set() or self._state == "applying" or not version or self._notes is not None:
            return
        self._notes = Metadata(self._manager, release_notes(version))
        self._notes.completed.connect(lambda result: self._finish_notes(version, result))
        self._notes.run()

    def _finish_notes(self, version: str, result: tuple[str, str] | Exception) -> None:
        self._notes = None
        if isinstance(result, Exception):
            logger.opt(exception=_log_exception(result)).warning(
                "Failed to fetch installed version release notes; version={}", version
            )
            self.installed_notes_failed.emit(version, _error_detail(result))
        else:
            self.installed_notes_loaded.emit(version, *result)
