import threading
from pathlib import Path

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
from app.gui.update.model import DownloadProgress
from app.gui.update.network import Metadata
from app.gui.update.scheduler import AutoUpdateScheduler
from app.i18n import lang, tr
from app.update.model import (
    MigrationPendingError,
    PackageManifest,
    PreparedUpdate,
    ReleaseAssetSpec,
    UpdateInfo,
    UpdateManifest,
    UpdatePathError,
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
        updater_protocol=1,
        assets={"windows-x86_64": asset},
    )
    package = PackageManifest(
        schema_version=1,
        version=manifest.version,
        tag=manifest.tag,
        commit=manifest.commit,
        updater_protocol=1,
        executable="app.exe",
        managed_entries=["app.exe"],
    )
    info = UpdateInfo(manifest, asset, "", "", "Bridge notes", "0.5.0")
    return PreparedUpdate(info, tmp_path / asset.name, tmp_path / "payload", package)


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
        updater._report_progress(0, 1000)
        assert events == [DownloadProgress(0, 1000)]
        updater._report_progress(200, 1000)
        updater._sample_progress()
        assert events[-1].bytes_per_second == 400
        updater._sample_progress()
        assert events[-1].bytes_per_second == 200
        updater._sample_progress()
        assert events[-1].bytes_per_second == 0
        updater._report_progress(600, 1000)
        updater._sample_progress()
        assert events[-1].bytes_per_second == 200
        updater._report_progress(1000, 1000)
        assert events[-1].verifying
        assert not updater._progress_timer.isActive()
        updater._finish_operation(update_module._Failed(None))
        updater.download()
        assert events[-1] == DownloadProgress(1000, 1000)
        updater._report_progress(0, 1000)
        assert events[-1] == DownloadProgress(0, 1000)
        updater._report_progress(25, 1000)
        updater._sample_progress()
        assert events[-1].bytes_per_second == 100
    finally:
        updater.close()
        app.processEvents()


def test_incompatible_check_localizes_only_manual_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(update_module, "IS_FROZEN", True)
    monkeypatch.setattr(update_module, "get_build_info", lambda: BuildInfo("0.3.0", "v0.3.0", None, 2))
    monkeypatch.setattr(Metadata, "start", lambda job, _url: job._fail(UpdatePathError("internal path detail")))
    updater = GuiUpdateController()
    errors: list[str] = []
    updater.error_occurred.connect(errors.append)
    updater.check(notify_errors=False)
    _finish_worker(updater)
    assert updater.state == "error"
    assert not errors
    updater.check(notify_errors=True)
    _finish_worker(updater)
    assert errors == [tr("update.error.no_path")]
    app.processEvents()


@pytest.mark.parametrize("stage", ["downloaded", "backup", "handed_off", "rechecked"])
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
    errors: list[str] = []
    updater.error_occurred.connect(errors.append)

    def fail() -> BuildInfo:
        raise UpdatePathError("internal path detail")

    monkeypatch.setattr(update_module, "get_build_info", fail)
    previous = lang.get_language()
    try:
        lang.set_language("zh_CN")
        updater._start_operation("check", "checking", lambda: updater._check_worker(True))
        worker = updater._thread
        assert worker is not None
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert not errors
        lang.set_language("en_US")
        app.processEvents()
        assert errors == [tr("update.error.no_path")]
    finally:
        lang.set_language(previous)
        updater.close()


def test_update_errors_omit_signed_queries_and_credentials() -> None:
    error = RuntimeError("Failed https://user:secret@example.com/file?signature=private")
    for message in (str(update_module._error_detail(error)), str(update_module._log_exception(error))):
        assert "example.com/file" in message
        assert "private" not in message
        assert "secret" not in message


def test_install_blocks_edits_and_exit_until_helper_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prepared: PreparedUpdate
) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(editor_module, "GLOBAL_CONFIG_FILE", tmp_path / "config.json")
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
            raise MigrationPendingError("internal migration detail")
        assert notes_cancelled.is_set()

    monkeypatch.setattr(UpdateService, "launch_helper", launch)
    updater = GuiUpdateController()
    exits: list[tuple[str, threading.Thread]] = []
    errors: list[str] = []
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
        window.switchTo(window.about_page)
        page = window._about_content
        assert page is not None
        for attempt in range(2):
            controller.updates.handle_update_action()
            _finish_worker(updater)
            assert "0.4.0" in page.update_card.button.text()
            assert "0.5.0" in page.update_card.contentLabel.text()
            controller.updates.handle_update_action()
            _finish_worker(updater)
            assert updater.state == "ready"
            if attempt == 1:
                monkeypatch.setattr(Metadata, "start", lambda _job, _url: None)
                updater.fetch_installed_release_notes("0.3.0")
                assert updater._notes is not None
                monkeypatch.setattr(updater._notes, "cancel", notes_cancelled.set)
            controller.updates.handle_update_action()
            assert not editor.isEnabled()
            assert not page.update_card.button.isEnabled()
            if attempt == 0:
                assert entered.wait(timeout=5)
                controller.actions.exit("tray")
                updater.install()
                updater.download()
                updater.check(notify_errors=True)
                assert not exits
                assert len(attempts) == 1
                release.set()
                _finish_worker(updater)
                assert errors == [tr("update.error.migration_pending")]
                assert not exits
                assert editor.isEnabled()
                assert page.update_card.button.isEnabled()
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
        try:
            updater._report_progress(1, 2)
        except InterruptedError:
            finished.set()
        return update_module._Failed(None)

    updater._start_operation("test-download", "downloading", download)
    assert started.wait(5)
    updater.close()
    assert finished.is_set()
    app.processEvents()
    updater._start_operation("unexpected", "checking", download)
    assert updater._thread is None
