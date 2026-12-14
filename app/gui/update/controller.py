import threading
from dataclasses import dataclass
lazy from collections.abc import Callable
lazy from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot

lazy from app.const import INSTALL_DIR, IS_FROZEN
lazy from app.i18n import tr
lazy from app.log import logger
lazy from app.update import PreparedUpdate, UpdateInfo
lazy from app.update.model import MigrationPendingError, UpdatePathError
lazy from app.update.service import UpdateService
lazy from app.utils.func import redact_url_credentials
lazy from app.version import get_version_display

lazy from .model import UpdateSnapshot, UpdateState


def _error_detail(exc: Exception) -> str:
    if isinstance(exc, MigrationPendingError):
        return tr("update.error.migration_pending")
    if isinstance(exc, UpdatePathError):
        return tr("update.error.no_path")
    return redact_url_credentials(str(exc))


@dataclass(frozen=True, slots=True)
class _Checked:
    service: UpdateService
    info: UpdateInfo | None


@dataclass(frozen=True, slots=True)
class _Downloaded:
    service: UpdateService
    prepared: PreparedUpdate


@dataclass(frozen=True, slots=True)
class _Failed:
    detail: str | None


type _Result = _Checked | _Downloaded | _Failed | None


class GuiUpdateController(QObject):
    state_changed = Signal(object)
    _operation_finished = Signal(object)
    installed_notes_loaded = Signal(str, str, str)
    installed_notes_failed = Signal(str, str)
    _installed_notes_finished = Signal(str, str, str, object)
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
        self._operation_finished.connect(self._finish_operation)
        self._installed_notes_finished.connect(self._finish_installed_notes)

    @staticmethod
    def cleanup_old_helpers(*, active_ready_file: Path | None = None) -> None:
        UpdateService.cleanup_old_helpers(active_ready_file=active_ready_file)

    @property
    def state(self) -> UpdateState:
        return self._state

    @property
    def has_checked_update(self) -> bool:
        return self._info is not None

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

    def join(self, timeout: float | None = None) -> None:
        for thread in (self._thread, self._notes_thread):
            if thread is not None:
                thread.join(timeout=timeout)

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
        service = self._service
        self._start_operation("update-download", "downloading", lambda: self._download_worker(info, service))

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

        self._start_operation("update-install", "applying", lambda: self._install_worker(service, prepared))

    @staticmethod
    def _install_worker(service: UpdateService, prepared: PreparedUpdate) -> _Failed | None:
        try:
            service.launch_helper(prepared)
        except Exception as exc:
            logger.opt(exception=exc).error(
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

    def _start_operation(
        self, name: str, state: UpdateState, target: Callable[[], _Result], *, notify_errors: bool = True
    ) -> None:
        if self._thread is not None or self._state == "applying":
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
        if isinstance(result, _Checked):
            self._service = result.service
            self._info = result.info
            self._prepared = None
            self._set_state("available" if result.info is not None else "current")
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

    @staticmethod
    def _check_worker(notify_errors: bool) -> _Checked | _Failed:
        try:
            service = UpdateService()
            info = service.check()
        except Exception as exc:
            logger.opt(exception=exc).error(
                "GUI update check failed; state={}, current_version={}, install_dir={!s}, notify_errors={}, thread={}",
                "checking",
                get_version_display(),
                INSTALL_DIR,
                notify_errors,
                threading.current_thread().name,
            )
            return _Failed(_error_detail(exc) if notify_errors else None)
        return _Checked(service, info)

    def _download_worker(self, info: UpdateInfo, service: UpdateService | None) -> _Downloaded | _Failed:
        try:
            if service is None:
                service = UpdateService()
            prepared = service.prepare(info, self.progress_changed.emit)
        except Exception as exc:
            logger.opt(exception=exc).error(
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
        if not version or self._notes_thread is not None:
            return
        thread = threading.Thread(
            target=self._installed_notes_worker,
            args=(version,),
            name="release-notes-fetch",
            daemon=True,
        )
        self._notes_thread = thread
        try:
            thread.start()
        except RuntimeError as exc:
            logger.exception("Cannot start release notes worker; version={}", version)
            self._finish_installed_notes(version, "", "", _error_detail(exc))

    def _installed_notes_worker(self, version: str) -> None:
        try:
            notes, url = UpdateService().fetch_release_notes(version)
        except Exception as exc:
            logger.opt(exception=exc).warning("Failed to fetch installed version release notes; version={}", version)
            self._installed_notes_finished.emit(version, "", "", _error_detail(exc))
            return
        self._installed_notes_finished.emit(version, notes, url, None)

    @Slot(str, str, str, object)
    def _finish_installed_notes(self, version: str, notes: str, url: str, detail: str | None) -> None:
        self._notes_thread = None
        if detail is not None:
            self.installed_notes_failed.emit(version, detail)
        else:
            self.installed_notes_loaded.emit(version, notes, url)
