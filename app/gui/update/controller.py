import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Signal
lazy from packaging.version import Version

lazy from app.const import IS_FROZEN
lazy from app.i18n import LocalizedText, tr_lazy
lazy from app.log import logger
lazy from app.update import (
    DownloadPhase,
    IncrementalError,
    PreparedUpdate,
    UpdateCancelled,
    UpdateError,
    UpdateErrorCode,
    UpdateInfo,
    UpdateService,
    cancellation_scope,
    check_release,
    checkpoint,
    release_notes,
    release_published,
    safe_update_exception,
)
lazy from app.version import UNKNOWN_VERSION, BuildInfo, get_build_info, get_version_display

from ..signals import TypedSignal, slot
lazy from .model import CHECKABLE_UPDATE_STATES, DownloadProgress, UpdateErrorDetail, UpdateSnapshot, UpdateState
lazy from .network import Download, Metadata, RangeDownload, create_manager
lazy from .progress import format_bytes


def _error_code(exc: Exception) -> str:
    if isinstance(exc, (UpdateError, IncrementalError)):
        return exc.code.value
    return UpdateErrorCode.UNEXPECTED.value


def _is_not_found(result: bool | Exception) -> bool:
    return (
        isinstance(result, UpdateError)
        and result.code is UpdateErrorCode.HTTP_STATUS
        and result.context["status"] == 404
    )


def _localized_error(error: UpdateError) -> LocalizedText:
    key = error.code.tr_key()
    if error.code is UpdateErrorCode.HTTP_STATUS:
        return tr_lazy(key, status=error.context["status"])
    if error.code is UpdateErrorCode.INSUFFICIENT_SPACE:
        return tr_lazy(
            key,
            required=format_bytes(error.context["required"]),
            available=format_bytes(error.context["available"]),
        )
    return tr_lazy(key)


def _error_detail(exc: Exception) -> UpdateErrorDetail:
    if isinstance(exc, UpdateError):
        return _localized_error(exc)
    return tr_lazy(UpdateErrorCode.UNEXPECTED.tr_key())


@dataclass(frozen=True, slots=True)
class _CheckReady:
    local: BuildInfo
    notify_errors: bool


@dataclass(frozen=True, slots=True)
class _Failed:
    detail: UpdateErrorDetail | None


type _Result = _CheckReady | PreparedUpdate | _Failed | None


class GuiUpdateController(QObject):
    state_changed = TypedSignal["UpdateSnapshot"]()
    _operation_finished = TypedSignal[_Result]()
    installed_notes_loaded = TypedSignal[str, str, str]()
    installed_notes_failed = TypedSignal[str, "UpdateErrorDetail"]()
    _bytes_received = TypedSignal["tuple[DownloadPhase, int, int]"]()
    progress_changed = TypedSignal["DownloadProgress"]()
    error_occurred = TypedSignal["UpdateErrorDetail"]()
    restart_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._state: UpdateState = UpdateState.IDLE if IS_FROZEN else UpdateState.UNSUPPORTED
        self._info: UpdateInfo | None = None
        self._prepared: PreparedUpdate | None = None
        self._service = UpdateService()
        # Only the serialized operation worker (or close after join) owns staging cleanup.
        self._owned_update: PreparedUpdate | None = None
        self._closing = threading.Event()
        self._thread: threading.Thread | None = None
        self._manager = create_manager(self)
        # Metadata is a QObject descendant. Its callbacks must not keep this parent alive.
        self._check: Metadata[UpdateInfo | None] | None = None
        self._notify_check_errors = False
        self._local: BuildInfo | None = None
        self._refresh: Metadata[UpdateInfo | None] | Metadata[bool] | None = None
        self._pending_bridge: UpdateInfo | None = None
        self._reading_update = False
        self._refresh_due = False
        self._notes: Metadata[tuple[str, str]] | None = None
        self._notes_version = ""
        self._download: Download | None = None
        self._ranges: RangeDownload | None = None
        self._downloaded = 0
        self._total = 0
        self._phase: DownloadPhase | None = None
        self._samples: deque[tuple[float, int]] = deque()
        self._progress_timer = QTimer(self)
        self._progress_timer.setInterval(500)
        self._progress_timer.timeout.connect(self._sample_progress)
        self._bytes_received.connect(self._record_bytes)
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
        self.cancel_refresh()
        self._stop_sampling()
        transfers = self._check, self._notes, self._download, self._ranges
        self._check = self._notes = self._download = self._ranges = None
        for transfer in transfers:
            if transfer is not None:
                transfer.cancel()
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
            self._set_state(UpdateState.UNSUPPORTED)
            return
        if self._reading_update and not notify_errors:
            self._refresh_due = True
            return
        self._refresh_due = False
        if self._state is UpdateState.AVAILABLE:
            if self._refresh is None and self._local is not None and not self._busy():
                self._refresh = Metadata(self._manager, check_release(self._local))
                self._refresh.completed.connect(self._finish_refresh)
                self._refresh.run()
            return
        self._start_operation(
            "update-check", UpdateState.CHECKING, lambda: self._check_worker(notify_errors), notify_errors=notify_errors
        )

    def cancel_refresh(self) -> None:
        self._refresh_due = False
        if self._refresh is not None:
            request, self._refresh = self._refresh, None
            self._pending_bridge = None
            request.cancel()

    def set_reading_update(self, reading: bool) -> None:
        self._reading_update = reading
        if reading and self._refresh is not None:
            self.cancel_refresh()
            self._refresh_due = True
        elif not reading and self._refresh_due:
            self._refresh_due = False
            if self._state in CHECKABLE_UPDATE_STATES:
                self.check(notify_errors=False)

    @slot
    def _finish_refresh(self, result: UpdateInfo | Exception | None) -> None:
        if self._refresh is None or self.sender() is not self._refresh:
            return
        self._refresh = None
        previous = self._info
        if previous is None:
            return
        before = previous.manifest
        if isinstance(result, Exception):
            logger.warning("Background update refresh failed; code={}", _error_code(result))
            # A withdrawn bridge can fail resolution before check_release returns a target.
            if _is_not_found(result) or (
                isinstance(result, UpdateError) and result.code is UpdateErrorCode.INVALID_MANIFEST
            ):
                self._probe_publication(before.tag)
            return
        # A stale latest response can also point at or below the installed version.
        if result is None or Version(result.manifest.version) < Version(before.version):
            self._probe_publication(before.tag)
            return
        after = result.manifest
        if after.version == before.version:
            if after != before:
                logger.warning("Ignoring changed update manifest for {}", before.version)
                return
            if result == previous:
                return
        if Version(result.latest_version) < Version(previous.latest_version):
            # The direct target remains valid even if the release beyond it was withdrawn.
            self._pending_bridge = result
            self._probe_publication(f"v{previous.latest_version}")
            return
        self._finish_check(result, False)

    def _probe_publication(self, tag: str) -> None:
        self._refresh = Metadata(self._manager, release_published(tag))
        self._refresh.completed.connect(self._finish_publication_check)
        self._refresh.run()

    @slot
    def _finish_publication_check(self, result: bool | Exception) -> None:
        if self._refresh is None or self.sender() is not self._refresh:
            return
        self._refresh = None
        bridge, self._pending_bridge = self._pending_bridge, None
        if result is False or _is_not_found(result):
            if bridge is not None:
                self._finish_check(bridge, False)
            else:
                self._info = None
                self._set_state(UpdateState.IDLE)

    def download(self) -> None:
        info = self._info
        if info is None:
            self.check(notify_errors=True)
            return
        if self._busy():
            return
        self.cancel_refresh()
        transfer = Download(self._manager, info.asset_url)
        ranges = RangeDownload(self._manager) if info.update_data_url is not None else None
        self._download = transfer
        self._ranges = ranges
        self._start_operation(
            "update-download", UpdateState.DOWNLOADING, lambda: self._download_worker(info, transfer, ranges)
        )

    def install(self) -> None:
        if self._state is not UpdateState.READY:
            return
        prepared = self._prepared
        if prepared is None:
            logger.error(
                "Cannot install GUI update: prepared update is unavailable; code=not_prepared, target_version={!r}",
                self.snapshot.version,
            )
            self._set_state(UpdateState.ERROR)
            self.error_occurred.emit(tr_lazy("update.error.not_prepared"))
            return

        if self._notes is not None:
            notes, self._notes = self._notes, None
            notes.cancel()
        self._start_operation("update-install", UpdateState.APPLYING, lambda: self._install_worker(prepared))

    def _install_worker(self, prepared: PreparedUpdate) -> _Failed | None:
        try:
            self._service.launch_helper(prepared)
            self._owned_update = None
        except Exception as exc:
            self._discard_staged()
            logger.opt(exception=safe_update_exception(exc)).error(
                "Failed to launch update helper; code={}, state={}, current_version={}, target_version={}",
                _error_code(exc),
                UpdateState.APPLYING.value,
                get_version_display(),
                prepared.info.manifest.version,
            )
            return _Failed(_error_detail(exc))
        return None

    def _busy(self) -> bool:
        return (
            self._closing.is_set()
            or self._thread is not None
            or self._check is not None
            or self._state is UpdateState.APPLYING
        )

    def _start_operation(
        self, name: str, state: UpdateState, target: Callable[[], _Result], *, notify_errors: bool = True
    ) -> None:
        if self._busy():
            return

        def run() -> None:
            try:
                with cancellation_scope(self._closing.is_set):
                    checkpoint()
                    result = target()
            except UpdateCancelled:
                result = _Failed(None)
            self._operation_finished.emit(result)

        thread = threading.Thread(target=run, name=name, daemon=True)
        self._thread = thread
        self._set_state(state)
        try:
            thread.start()
        except RuntimeError as exc:
            logger.opt(exception=safe_update_exception(exc)).error(
                "Cannot start GUI update worker; code={}, operation={}", _error_code(exc), name
            )
            self._finish_operation(_Failed(_error_detail(exc) if notify_errors else None))

    @slot
    def _finish_operation(self, result: _Result) -> None:
        self._thread = None
        if self._closing.is_set():
            return
        if self._download is not None or self._ranges is not None:
            self._stop_sampling()
            for transfer in (self._download, self._ranges):
                if transfer is not None:
                    transfer.cancel()
            self._download = None
            self._ranges = None
        if isinstance(result, _CheckReady):
            self._local = result.local
            self._notify_check_errors = result.notify_errors
            self._check = Metadata(self._manager, check_release(result.local))
            self._check.completed.connect(self._receive_check)
            self._check.run()
        elif isinstance(result, PreparedUpdate):
            self._prepared = result
            self._set_state(UpdateState.READY)
        elif isinstance(result, _Failed):
            self._prepared = None
            self._set_state(UpdateState.ERROR)
            if result.detail is not None:
                self.error_occurred.emit(result.detail)
        else:
            self.restart_requested.emit()

    def _check_worker(self, notify_errors: bool) -> _CheckReady | _Failed:
        try:
            self._discard_staged()
            local = get_build_info()
            if local is None or local.version == UNKNOWN_VERSION:
                raise UpdateErrorCode.LOCAL_BUILD_UNAVAILABLE.error()
            return _CheckReady(local, notify_errors)
        except Exception as exc:
            logger.opt(exception=safe_update_exception(exc)).error(
                "GUI update check failed; code={}, state={}, current_version={}, notify_errors={}, thread={}",
                _error_code(exc),
                UpdateState.CHECKING.value,
                get_version_display(),
                notify_errors,
                threading.current_thread().name,
            )
            return _Failed(_error_detail(exc) if notify_errors else None)

    @slot
    def _receive_check(self, result: UpdateInfo | Exception | None) -> None:
        if self._check is None or self.sender() is not self._check:
            return
        self._check = None
        self._finish_check(result, self._notify_check_errors)

    def _finish_check(self, result: UpdateInfo | Exception | None, notify_errors: bool) -> None:
        if isinstance(result, Exception):
            logger.opt(exception=safe_update_exception(result)).error(
                "GUI update check failed; code={}", _error_code(result)
            )
            self._finish_operation(_Failed(_error_detail(result) if notify_errors else None))
            return
        self._info = result
        self._prepared = None
        self._set_state(UpdateState.AVAILABLE if result is not None else UpdateState.CURRENT)

    def _report_progress(self, phase: DownloadPhase, downloaded: int, total: int) -> None:
        self._bytes_received.emit((phase, downloaded, total))

    def _stop_sampling(self) -> None:
        self._progress_timer.stop()
        self._samples.clear()

    @slot
    def _record_bytes(self, payload: tuple[DownloadPhase, int, int]) -> None:
        if self._info is None or self._download is None or self._closing.is_set():
            return
        phase, downloaded, total = payload
        self._phase = phase if self._info.update_data_url is not None else None
        if downloaded == 0:
            self._downloaded = 0
            self._total = total
            self._samples.clear()
            self._samples.append((monotonic(), 0))
            self._progress_timer.start()
            self.progress_changed.emit(DownloadProgress(0, total, phase=self._phase))
            return
        self._downloaded = downloaded
        self._total = total
        if total > 0 and downloaded == total:
            self._stop_sampling()
            self.progress_changed.emit(DownloadProgress(downloaded, total, phase=self._phase))
        elif not self._samples:
            self._samples.append((monotonic(), 0))
            self._progress_timer.start()

    @slot
    def _sample_progress(self) -> None:
        if self._info is None or self._download is None or not self._samples or self._closing.is_set():
            return
        now = monotonic()
        # Keep the sample straddling the window boundary despite timer jitter.
        while len(self._samples) > 1 and self._samples[1][0] <= now - 2:
            self._samples.popleft()
        start, previous = self._samples[0]
        if now <= start:
            return
        speed = (self._downloaded - previous) / (now - start)
        self._samples.append((now, self._downloaded))
        self.progress_changed.emit(DownloadProgress(self._downloaded, self._total, speed, phase=self._phase))

    def _download_worker(
        self, info: UpdateInfo, transfer: Download, ranges: RangeDownload | None
    ) -> PreparedUpdate | _Failed:
        try:
            self._discard_staged()
            if ranges is None:
                prepared = self._service.prepare(info, transfer.chunks(), self._report_progress)
            else:
                prepared = self._service.prepare(
                    info, transfer.chunks(), self._report_progress, fetch_range=ranges.chunks
                )
            self._owned_update = prepared
        except Exception as exc:
            logger.opt(exception=safe_update_exception(exc)).error(
                "GUI update download failed; code={}, state={}, target_version={}, "
                "expected_size={}, expected_sha256={}, thread={}",
                _error_code(exc),
                UpdateState.DOWNLOADING.value,
                info.manifest.version,
                info.asset.size,
                info.asset.sha256,
                threading.current_thread().name,
            )
            return _Failed(_error_detail(exc))
        return prepared

    def _set_state(self, state: UpdateState) -> None:
        self._state = state
        self.emit_current_state()

    def fetch_installed_release_notes(self, version: str) -> None:
        if self._closing.is_set() or self._state is UpdateState.APPLYING or not version or self._notes is not None:
            return
        self._notes_version = version
        self._notes = Metadata(self._manager, release_notes(version))
        self._notes.completed.connect(self._finish_notes)
        self._notes.run()

    @slot
    def _finish_notes(self, result: tuple[str, str] | Exception) -> None:
        if self._notes is None or self.sender() is not self._notes:
            return
        self._notes = None
        version = self._notes_version
        if isinstance(result, Exception):
            logger.opt(exception=safe_update_exception(result)).warning(
                "Failed to fetch installed version release notes; code={}, version={}",
                _error_code(result),
                version,
            )
            self.installed_notes_failed.emit(version, _error_detail(result))
        else:
            self.installed_notes_loaded.emit(version, *result)
