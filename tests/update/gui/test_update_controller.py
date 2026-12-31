import threading
import weakref
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import cast

import loguru
import pytest
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

import app.gui.config.editor.widget as editor_module
import app.gui.update.controller as update_module
import app.update.service as service_module
from app.config import GlobalConfig
from app.gui.controller import Controller
from app.gui.logging import LogBridge
from app.gui.runtime import TaskRuntime
from app.gui.state import GUIState
from app.gui.update.controller import GuiUpdateController
from app.gui.update.model import DownloadProgress, UpdateErrorDetail, UpdateSnapshot, UpdateState
from app.gui.update.network import Metadata
from app.gui.update.scheduler import AutoUpdateScheduler
from app.i18n import LocalizedText, lang, tr
from app.log import logger
from app.update import (
    DownloadPhase,
    IncrementalErrorCode,
    UpdateCancelled,
    UpdateError,
    UpdateErrorCode,
    checkpoint,
    safe_update_exception,
)
from app.update.model import (
    PackageManifest,
    PreparedUpdate,
    ReleaseAssetSpec,
    UpdateInfo,
    UpdateManifest,
)
from app.update.service import UpdateService
from app.version import BuildInfo


def _finish_worker(updater: GuiUpdateController) -> None:
    pending = updater.snapshot
    worker = updater._thread
    assert worker is not None
    worker.join(timeout=5)
    assert not worker.is_alive()
    # A completed worker must not expose new metadata before the GUI commits the result.
    assert updater.snapshot == pending
    updater.check(notify_errors=True)
    assert updater._thread is worker
    QApplication.processEvents()


@pytest.fixture
def prepared(tmp_path: Path) -> PreparedUpdate:
    asset = ReleaseAssetSpec(name="app.zip", size=1, sha256="a" * 64)
    manifest = UpdateManifest(
        schema_version=1,
        version="0.4.0",
        min_upgrade_version="0.3.0",
        compatible_releases=[],
        tag="v0.4.0",
        commit="a" * 40,
        updater_protocol=2,
        assets={"windows-x86_64": asset},
    )
    package = PackageManifest(
        schema_version=1,
        version=manifest.version,
        tag=manifest.tag,
        commit=manifest.commit,
        updater_protocol=manifest.updater_protocol,
        executable="app.exe",
        managed_entries=["app.exe"],
    )
    info = UpdateInfo(manifest, asset, "", "", "Bridge notes", "0.5.0")
    return PreparedUpdate(info, tmp_path / asset.name, tmp_path / "payload", package)


@pytest.fixture
def available(monkeypatch: pytest.MonkeyPatch, prepared: PreparedUpdate) -> Iterator[GuiUpdateController]:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(update_module, "IS_FROZEN", True)
    monkeypatch.setattr(update_module, "get_build_info", lambda: BuildInfo("0.3.0", "v0.3.0", None, 2))
    monkeypatch.setattr(Metadata, "start", lambda job, _url: job._finish(prepared.info))
    updater = GuiUpdateController()
    updater.check(notify_errors=False)
    _finish_worker(updater)
    monkeypatch.setattr(Metadata, "start", lambda _job, _url: None)
    try:
        yield updater
    finally:
        updater.close()
        app.processEvents()


def _refresh(updater: GuiUpdateController) -> Metadata[UpdateInfo | None]:
    updater.check(notify_errors=False)
    assert updater.state is UpdateState.AVAILABLE
    request = updater._refresh
    assert request is not None
    return cast("Metadata[UpdateInfo | None]", request)


def _publication_probe(updater: GuiUpdateController) -> Metadata[bool]:
    probe = updater._refresh
    assert probe is not None
    return cast("Metadata[bool]", probe)


def _candidate(info: UpdateInfo, version: str) -> UpdateInfo:
    manifest = info.manifest.model_copy(update={"version": version, "tag": f"v{version}"})
    return replace(info, manifest=manifest, release_notes=f"Notes {version}", latest_version=version)


def test_refresh_preserves_verified_target_on_failure_or_mutation(
    available: GuiUpdateController, prepared: PreparedUpdate
) -> None:
    info = prepared.info
    events: list[UpdateSnapshot | UpdateErrorDetail] = []
    available.state_changed.connect(events.append)
    available.error_occurred.connect(events.append)
    request = _refresh(available)
    assert _refresh(available) is request
    request._fail(UpdateErrorCode.NETWORK_FAILED.error())
    _refresh(available)._finish(info)
    changed = info.manifest.model_copy(deep=True)
    changed.assets["windows-x86_64"].sha256 = "e" * 64
    _refresh(available)._finish(replace(info, manifest=changed))
    assert available._info is info
    assert events == []
    _refresh(available)._finish(replace(info, latest_version="0.5.1"))
    assert available.snapshot.latest_version == "0.5.1"
    assert events == [available.snapshot]
    _refresh(available)._finish(_candidate(info, "0.5.2"))
    assert available.snapshot.release_notes == "Notes 0.5.2"


@pytest.mark.parametrize("failure", [UpdateErrorCode.HTTP_STATUS, UpdateErrorCode.INVALID_MANIFEST])
@pytest.mark.parametrize("publication", ["published", "prerelease", "missing", "unavailable", "invalid"])
def test_failed_bridge_refresh_rechecks_previous_tag(
    available: GuiUpdateController,
    prepared: PreparedUpdate,
    monkeypatch: pytest.MonkeyPatch,
    failure: UpdateErrorCode,
    publication: str,
) -> None:
    urls: list[str] = []
    events: list[UpdateSnapshot | UpdateErrorDetail] = []
    monkeypatch.setattr(Metadata, "start", lambda _job, url: urls.append(url))
    available.state_changed.connect(events.append)
    available.error_occurred.connect(events.append)
    request = _refresh(available)
    request._fail(failure.error(status=404) if failure is UpdateErrorCode.HTTP_STATUS else failure.error())
    probe = _publication_probe(available)
    assert urls[-1].endswith("/releases/tags/v0.4.0")
    assert available._info is prepared.info
    assert not events
    if publication in {"published", "prerelease"}:
        prerelease = b"true" if publication == "prerelease" else b"false"
        with pytest.raises(StopIteration) as completed:
            probe._workflow.send(
                b'{"tag_name":"v0.4.0","html_url":"https://example.com/release","draft":false,"assets":[],"prerelease":'
                + prerelease
                + b"}"
            )
        probe._finish(completed.value.value)
    elif publication == "invalid":
        probe._fail(UpdateErrorCode.INVALID_MANIFEST.error())
    else:
        probe._fail(UpdateErrorCode.HTTP_STATUS.error(status=404 if publication == "missing" else 503))
    assert available._refresh is None
    if publication in {"missing", "prerelease"}:
        assert available.state is UpdateState.IDLE
        assert available._info is None
        assert events == [available.snapshot]
    else:
        assert available._info is prepared.info
        assert not events


@pytest.mark.parametrize("no_update", [True, False])
@pytest.mark.parametrize("status", [200, 404, 503])
def test_regressed_target_requires_confirmed_withdrawal(
    available: GuiUpdateController, prepared: PreparedUpdate, status: int, no_update: bool
) -> None:
    _refresh(available)._finish(None if no_update else _candidate(prepared.info, "0.3.9"))
    probe = _publication_probe(available)
    if status == 200:
        probe._finish(True)
    else:
        probe._fail(UpdateErrorCode.HTTP_STATUS.error(status=status))
    if status == 404:
        assert available.state is UpdateState.IDLE
        assert available._info is None
    else:
        assert available._info is prepared.info


@pytest.mark.parametrize("latest", ["0.4.1", "0.4.0"])
@pytest.mark.parametrize("status", [200, 404, 503])
def test_latest_regression_preserves_bridge_until_confirmed(
    available: GuiUpdateController, prepared: PreparedUpdate, monkeypatch: pytest.MonkeyPatch, latest: str, status: int
) -> None:
    urls: list[str] = []
    monkeypatch.setattr(Metadata, "start", lambda _job, url: urls.append(url))
    before = available.snapshot
    _refresh(available)._finish(replace(prepared.info, latest_version=latest))
    assert urls[-1].endswith("/releases/tags/v0.5.0")
    assert available.snapshot == before
    probe = _publication_probe(available)
    if status == 200:
        probe._finish(True)
    else:
        probe._fail(UpdateErrorCode.HTTP_STATUS.error(status=status))
    assert available.snapshot == (replace(before, latest_version=latest) if status == 404 else before)


@pytest.mark.parametrize("download", [False, True])
@pytest.mark.parametrize("bridge", [False, True])
def test_publication_probe_cannot_override_download_or_close(
    available: GuiUpdateController,
    prepared: PreparedUpdate,
    monkeypatch: pytest.MonkeyPatch,
    download: bool,
    bridge: bool,
) -> None:
    previous = available.snapshot
    _refresh(available)._finish(replace(prepared.info, latest_version="0.4.0") if bridge else None)
    probe = _publication_probe(available)
    if download:
        monkeypatch.setattr(available, "_download_worker", lambda *_args: prepared)
        available.download()
    else:
        available.close()
    probe.completed.emit(False)
    assert available.snapshot == (replace(previous, state=UpdateState.DOWNLOADING) if download else previous)
    if download:
        _finish_worker(available)
        assert available._prepared is prepared


@pytest.mark.parametrize("manual_retry", [True, False])
def test_failed_download_defers_only_automatic_checks_while_reading(
    available: GuiUpdateController, monkeypatch: pytest.MonkeyPatch, prepared: PreparedUpdate, manual_retry: bool
) -> None:
    monkeypatch.setattr(available, "_download_worker", lambda *_args: update_module._Failed(None))
    available.set_reading_update(True)
    available.download()
    _finish_worker(available)
    assert available.state is UpdateState.ERROR
    available.check(notify_errors=False)
    available.check(notify_errors=False)
    assert available.state is UpdateState.ERROR
    assert available._info is prepared.info
    if manual_retry:
        available.check(notify_errors=True)
    else:
        available.set_reading_update(False)
    assert available.state is UpdateState.CHECKING
    _finish_worker(available)
    assert available._check is not None
    available._check._finish(_candidate(prepared.info, "0.5.2"))
    assert available.snapshot.version == "0.5.2"
    available.set_reading_update(False)
    assert available._refresh is None


def test_disabling_auto_check_drops_pending_and_inflight_refresh(available: GuiUpdateController) -> None:
    timer = AutoUpdateScheduler(available)
    timer.sync(True)
    pending = _refresh(available)
    timer.sync(False)
    pending.completed.emit(None)
    assert available.snapshot.version == "0.4.0"
    timer.sync(True)
    available.set_reading_update(True)
    timer.check_if_due()
    timer.sync(False)
    available.set_reading_update(False)
    assert available._refresh is None
    assert available.snapshot.version == "0.4.0"


def test_download_preempts_refresh_and_ignores_late_results(
    available: GuiUpdateController, prepared: PreparedUpdate, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _refresh(available)
    monkeypatch.setattr(available, "_download_worker", lambda *_args: prepared)
    available.download()
    request.completed.emit(_candidate(prepared.info, "0.5.2"))
    assert available.state is UpdateState.DOWNLOADING
    assert available.snapshot.version == "0.4.0"
    _finish_worker(available)
    assert available.state is UpdateState.READY
    assert available._prepared is prepared


def test_download_speed_stall_recovery_and_retry(monkeypatch: pytest.MonkeyPatch, prepared: PreparedUpdate) -> None:
    app = QApplication.instance() or QApplication([])
    updater = GuiUpdateController()
    prepared.info.asset.size = 1000
    updater._info = prepared.info
    monkeypatch.setattr(updater, "_start_operation", lambda *_args: None)
    clock = iter((0.0, 0.5, 1.0, 2.5, 3.0, 4.0, 4.25))
    monkeypatch.setattr(update_module, "monotonic", lambda: next(clock))
    events: list[DownloadProgress] = []
    updater.progress_changed.connect(events.append)
    try:
        updater.download()
        assert events == []
        updater._report_progress(DownloadPhase.FULL, 0, 1000)
        assert events == [DownloadProgress(0, 1000)]
        updater._report_progress(DownloadPhase.FULL, 200, 1000)
        updater._sample_progress()
        assert events[-1].bytes_per_second == 400
        updater._sample_progress()
        assert events[-1].bytes_per_second == 200
        updater._sample_progress()
        assert events[-1].bytes_per_second == 0
        updater._report_progress(DownloadPhase.FULL, 600, 1000)
        updater._sample_progress()
        assert events[-1].bytes_per_second == 200
        updater._report_progress(DownloadPhase.FULL, 1000, 1000)
        assert events[-1].verifying
        assert not updater._progress_timer.isActive()
        updater._finish_operation(update_module._Failed(None))
        updater.download()
        assert events[-1] == DownloadProgress(1000, 1000)
        updater._report_progress(DownloadPhase.FULL, 0, 1000)
        assert events[-1] == DownloadProgress(0, 1000)
        updater._report_progress(DownloadPhase.FULL, 25, 1000)
        updater._sample_progress()
        assert events[-1].bytes_per_second == 100
    finally:
        updater.close()
        app.processEvents()


@pytest.mark.parametrize("notes", [False, True], ids=["check", "notes"])
@pytest.mark.parametrize("cancel", [False, True], ids=["complete", "cancel"])
def test_metadata_does_not_retain_controller_until_deferred_delete(
    monkeypatch: pytest.MonkeyPatch, notes: bool, cancel: bool
) -> None:
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(Metadata, "start", lambda _job, _url: None)
    updater = GuiUpdateController()
    loaded: list[str] = []
    updater.installed_notes_loaded.connect(lambda version, *_: loaded.append(version))
    destroyed: list[str] = []
    updater.destroyed.connect(lambda: destroyed.append("controller"))

    def complete[T](controller: GuiUpdateController, job: Metadata[T] | None, result: T) -> None:
        assert job is not None
        job.destroyed.connect(lambda: destroyed.append("metadata"))
        if cancel:
            previous = controller.snapshot
            controller.close()
            job.completed.emit(result)
            assert controller.snapshot == previous
            assert not loaded
        else:
            job._finish(result)
            if notes:
                assert loaded == ["0.3.5"]
            else:
                assert controller.state is UpdateState.CURRENT
            controller.close()

    if notes:
        updater.fetch_installed_release_notes("0.3.5")
        complete(updater, updater._notes, ("notes", "url"))
    else:
        updater._finish_operation(update_module._CheckReady(BuildInfo("0.3.5", "v0.3.5", None, 2), False))
        complete(updater, updater._check, None)

    # Releasing the last controller reference inside its child's destructor can crash Qt.
    owner = weakref.ref(updater)
    del updater
    assert owner() is None
    # Observe this object tree without flushing unrelated deferred deletes in the worker.
    assert destroyed == ["controller", "metadata"]


def test_incompatible_check_localizes_only_manual_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(update_module, "IS_FROZEN", True)
    monkeypatch.setattr(update_module, "get_build_info", lambda: BuildInfo("0.3.0", "v0.3.0", None, 2))
    monkeypatch.setattr(Metadata, "start", lambda job, _url: job._fail(UpdateErrorCode.NO_UPGRADE_PATH.error()))
    updater = GuiUpdateController()
    errors: list[UpdateErrorDetail] = []
    updater.error_occurred.connect(errors.append)
    updater.check(notify_errors=False)
    _finish_worker(updater)
    assert updater.state is UpdateState.ERROR
    assert not errors
    updater.check(notify_errors=True)
    _finish_worker(updater)
    assert [str(error) for error in errors] == [tr("update.error.no_upgrade_path")]
    app.processEvents()


@pytest.mark.parametrize(
    "stage", ["downloaded", "backup", "handed_off", "rechecked", "invalid_helper", "launch_failed"]
)
def test_download_discards_only_unclaimed_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prepared: PreparedUpdate, stage: str
) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(update_module, "IS_FROZEN", True)
    monkeypatch.setattr(service_module, "UPDATES_DIR", tmp_path)
    monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig())
    monkeypatch.setattr(update_module, "get_build_info", lambda: BuildInfo("0.3.0", "v0.3.0", None, 2))
    monkeypatch.setattr(Metadata, "start", lambda job, _url: job._finish(prepared.info))
    root = tmp_path / "transaction"
    payload = root / "staging" / service_module.APP_NAME
    payload.mkdir(parents=True)
    unrelated = tmp_path / "other"
    unrelated.mkdir()

    def prepare(_service: UpdateService, info: UpdateInfo, _chunks: object, _progress: object) -> PreparedUpdate:
        return PreparedUpdate(info, root / "app.zip", payload, prepared.package_manifest)

    monkeypatch.setattr(UpdateService, "prepare", prepare)
    updater = GuiUpdateController()
    updater.check(notify_errors=True)
    _finish_worker(updater)
    updater.download()
    if stage == "backup":
        (root / "backup").mkdir()
    elif stage in {"invalid_helper", "launch_failed"}:
        _finish_worker(updater)
        (root / "app.zip").write_bytes(b"archive")

        def reject(_self: UpdateService, _update: PreparedUpdate) -> None:
            code = UpdateErrorCode.HELPER_INVALID if stage == "invalid_helper" else UpdateErrorCode.HELPER_FAILED
            raise code.error()

        monkeypatch.setattr(UpdateService, "launch_helper", reject)
        updater.install()
        _finish_worker(updater)
        assert updater.state is UpdateState.ERROR
        assert not root.exists()
    elif stage == "handed_off":
        _finish_worker(updater)
        monkeypatch.setattr(UpdateService, "launch_helper", lambda _self, _update: None)
        updater.install()
        _finish_worker(updater)
    elif stage == "rechecked":
        _finish_worker(updater)
        updater.check(notify_errors=True)
        _finish_worker(updater)
        assert not root.exists()
    updater.close()
    app.processEvents()
    assert root.exists() == (stage in {"backup", "handed_off"})
    assert unrelated.is_dir()


def test_queued_worker_error_uses_language_at_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    app = QApplication.instance() or QApplication([])
    updater = GuiUpdateController()
    errors: list[UpdateErrorDetail] = []
    updater.error_occurred.connect(errors.append)

    def fail() -> BuildInfo:
        raise UpdateErrorCode.NO_UPGRADE_PATH.error()

    monkeypatch.setattr(update_module, "get_build_info", fail)
    previous = lang.get_language()
    try:
        lang.set_language("zh_CN")
        updater._start_operation("check", UpdateState.CHECKING, lambda: updater._check_worker(True))
        worker = updater._thread
        assert worker is not None
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert not errors
        lang.set_language("en_US")
        app.processEvents()
        assert [str(error) for error in errors] == [tr("update.error.no_upgrade_path")]
        lang.set_language("lzh")
        assert [str(error) for error in errors] == [tr("update.error.no_upgrade_path")]
    finally:
        lang.set_language(previous)
        updater.close()


def test_check_reports_local_build_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(update_module, "IS_FROZEN", True)
    monkeypatch.setattr(update_module, "get_build_info", lambda: None)
    updater = GuiUpdateController()
    errors: list[UpdateErrorDetail] = []
    updater.error_occurred.connect(errors.append)
    try:
        updater.check(notify_errors=True)
        _finish_worker(updater)
        assert updater.state is UpdateState.ERROR
        assert [str(error) for error in errors] == [tr("update.error.local_build_unavailable")]
    finally:
        updater.close()
        app.processEvents()


@pytest.mark.parametrize("language", lang.supported_languages)
def test_error_details_localize_all_codes(language: str) -> None:
    previous = lang.get_language()
    lang.set_language(language)
    try:
        for code in UpdateErrorCode:
            context: dict[str, int] = {}
            expected: dict[str, str | int] = {}
            if code is UpdateErrorCode.HTTP_STATUS:
                context["status"] = 503
                expected["status"] = 503
            elif code is UpdateErrorCode.INSUFFICIENT_SPACE:
                context.update(required=2 * 1024**3, available=512 * 1024**2)
                expected.update(required="2.00 GiB", available="512.00 MiB")
            detail = update_module._error_detail(code.error(**context))
            assert isinstance(detail, LocalizedText)
            assert str(detail) == tr(code.tr_key(), **expected)
            assert "{" not in str(detail)
        for code in IncrementalErrorCode:
            detail = update_module._error_detail(code.error())
            assert isinstance(detail, LocalizedText)
            assert str(detail) == tr("update.error.unexpected")
            assert "{" not in str(detail)
        unexpected = update_module._error_detail(RuntimeError("raw English detail https://example.com/file"))
        assert isinstance(unexpected, LocalizedText)
        assert str(unexpected) == tr("update.error.unexpected")
        assert "raw English detail" not in str(unexpected)
        assert "example.com" not in str(unexpected)
    finally:
        lang.set_language(previous)


def test_terminal_update_logs_stable_code_without_raw_details(monkeypatch: pytest.MonkeyPatch) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(update_module, "IS_FROZEN", True)

    def fail() -> BuildInfo:
        try:
            raise RuntimeError("validation input=private-token https://user:secret@example.com/file?signature=private")
        except RuntimeError as inner:
            raise UpdateErrorCode.DOWNLOAD_CHECKSUM_MISMATCH.error() from inner

    monkeypatch.setattr(update_module, "get_build_info", fail)
    updater = GuiUpdateController()
    messages: list[loguru.Message] = []
    errors: list[UpdateErrorDetail] = []
    sink = logger.add(messages.append, level="ERROR", diagnose=False, backtrace=False)
    updater.error_occurred.connect(errors.append)
    try:
        updater.check(notify_errors=True)
        _finish_worker(updater)
        assert updater.state is UpdateState.ERROR
    finally:
        logger.remove(sink)
        updater.close()
        app.processEvents()
    assert [str(error) for error in errors] == [tr("update.error.download_checksum_mismatch")]
    assert len(messages) == 1
    record = messages[0].record
    assert "code=download_checksum_mismatch" in record["message"]
    exception = record["exception"]
    assert exception is not None
    assert exception.traceback is not None
    rendered = f"{record['message']}\n{exception.traceback}"
    assert "private-token" not in rendered
    assert "secret" not in rendered
    assert "signature" not in rendered


def test_update_errors_omit_signed_queries_and_credentials() -> None:
    error = RuntimeError("Failed https://user:secret@example.com/file?signature=private")
    detail = update_module._error_detail(error)
    assert str(detail) == tr("update.error.unexpected")
    assert "secret" not in str(detail)
    assert "private" not in str(detail)
    with pytest.raises(RuntimeError) as raised:
        raise error
    exc = raised.value
    logged = safe_update_exception(exc)
    assert logged.__traceback__ is exc.__traceback__
    assert exc.__traceback__ is not None
    assert "RuntimeError" in str(logged)
    assert "example.com/file" not in str(logged)
    assert "private" not in str(logged)
    assert "secret" not in str(logged)

    def raise_chained() -> UpdateError:
        try:
            raise error
        except RuntimeError as inner:
            raise UpdateErrorCode.NETWORK_FAILED.error() from inner

    with pytest.raises(UpdateError) as chained:
        raise_chained()
    logged = safe_update_exception(chained.value)
    assert logged.__traceback__ is chained.value.__traceback__
    assert str(logged) == "Update request failed"
    assert "example.com/file" not in str(logged)
    assert "private" not in str(logged)
    assert "secret" not in str(logged)


def test_install_blocks_edits_and_exit_until_helper_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prepared: PreparedUpdate
) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(editor_module, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
    monkeypatch.setattr(editor_module, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(update_module, "IS_FROZEN", True)
    monkeypatch.setattr(update_module, "get_build_info", lambda: BuildInfo("0.3.0", "v0.3.0", None, 2))
    monkeypatch.setattr(Metadata, "start", lambda job, _url: job._finish(prepared.info))
    monkeypatch.setattr(UpdateService, "prepare", lambda _self, _info, _chunks, _progress: prepared)
    entered = threading.Event()
    release = threading.Event()
    gui_thread = threading.current_thread()
    attempts: list[threading.Thread] = []
    notes_cancelled = threading.Event()

    def launch(_service: UpdateService, update: PreparedUpdate) -> None:
        assert update is prepared
        attempts.append(threading.current_thread())
        if len(attempts) == 1:
            entered.set()
            assert release.wait(timeout=5)
            raise UpdateErrorCode.HELPER_FAILED.error()
        assert notes_cancelled.is_set()

    monkeypatch.setattr(UpdateService, "launch_helper", launch)
    updater = GuiUpdateController()
    exits: list[tuple[str, threading.Thread]] = []
    errors: list[UpdateErrorDetail] = []
    controller = Controller(
        gui_state=GUIState(),
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=AutoUpdateScheduler(updater),
        tray_available=False,
        on_exit=lambda source: exits.append((source, threading.current_thread())),
    )
    updater.error_occurred.connect(errors.append)
    window = controller.window
    editor = window.config_editor
    try:
        editor.finish_pending_operations()
        assert editor.isEnabled()
        window.switchTo(window.about_page)
        page = window._about_content
        assert page is not None
        button = page.update_card.button
        for attempt in range(2):
            button.click()
            _finish_worker(updater)
            assert button.text() == tr("update.action.download", version="0.4.0")
            assert "0.5.0" in page.update_card.contentLabel.text()
            button.click()
            _finish_worker(updater)
            assert updater.state is UpdateState.READY
            assert button.text() == tr("update.action.restart")
            if attempt == 1:
                monkeypatch.setattr(Metadata, "start", lambda _job, _url: None)
                updater.fetch_installed_release_notes("0.3.0")
                assert updater._notes is not None
                monkeypatch.setattr(updater._notes, "cancel", notes_cancelled.set)
            button.click()
            assert not editor.isEnabled()
            assert not button.isEnabled()
            if attempt == 0:
                assert entered.wait(timeout=5)
                window.goto_config_page()
                app.processEvents()
                assert not editor.isEnabled()
                window.switchTo(window.about_page)
                controller.actions.exit("tray")
                updater.install()
                updater.download()
                updater.check(notify_errors=True)
                assert not exits
                assert len(attempts) == 1
                release.set()
                _finish_worker(updater)
                assert [str(error) for error in errors] == [tr("update.error.helper_failed")]
                assert not exits
                assert editor.isEnabled()
                assert button.isEnabled()
                assert button.text() == tr("update.action.retry")
        _finish_worker(updater)
        assert len(attempts) == 2
        assert gui_thread not in attempts
        assert exits == [("update_restart", gui_thread)]
    finally:
        release.set()
        controller.close()
        app.processEvents()


def test_closing_updater_waits_for_download_and_rejects_new_work() -> None:
    app = QApplication.instance() or QApplication([])
    updater = GuiUpdateController()
    started = threading.Event()
    finished = threading.Event()

    def download() -> update_module._Failed:
        started.set()
        assert updater._closing.wait(5)
        updater._report_progress(DownloadPhase.FULL, 1, 2)
        try:
            checkpoint()
        except UpdateCancelled:
            finished.set()
            raise
        raise AssertionError("Closing must cancel local processing")

    updater._start_operation("test-download", UpdateState.DOWNLOADING, download)
    assert started.wait(5)
    updater.close()
    assert finished.is_set()
    app.processEvents()
    updater._start_operation("unexpected", UpdateState.CHECKING, download)
    assert updater._thread is None


def test_close_during_helper_handoff_preserves_staging(
    monkeypatch: pytest.MonkeyPatch, prepared: PreparedUpdate
) -> None:
    app = QApplication.instance() or QApplication([])
    updater = GuiUpdateController()
    updater._prepared = updater._owned_update = prepared
    updater._state = UpdateState.READY
    started = threading.Event()
    discarded: list[PreparedUpdate] = []

    def launch(_service: UpdateService, _prepared: PreparedUpdate) -> None:
        started.set()
        assert updater._closing.wait(5)

    monkeypatch.setattr(UpdateService, "launch_helper", launch)
    monkeypatch.setattr(UpdateService, "discard", staticmethod(discarded.append))
    updater.install()
    assert started.wait(5)
    updater.close()
    app.processEvents()
    assert not discarded
