import hashlib
import os
import random
import re
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterable, Iterator
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QWidget

import app.gui.update.controller as controller_module
import app.gui.update.network as network_module
import app.update.service as service
from app.config import GlobalConfig
from app.gui.release_notes.dialog import ReleaseNotesDialog
from app.gui.shell import AboutPage
from app.gui.update.controller import GuiUpdateController
from app.gui.update.model import DownloadProgress, UpdateSnapshot, UpdateState
from app.i18n import LocalizedText, lang, tr
from app.update import DownloadPhase, UpdateCancelled, UpdateError, UpdateErrorCode, checkpoint
from app.update.container import UpdateDataIndex
from app.update.model import (
    DigestSpec,
    PackageManifest,
    PreparedUpdate,
    ReleaseAssetSpec,
    UpdateDataSpec,
    UpdateInfo,
    UpdateManifest,
    current_platform_key,
    expected_executable_name,
)
from app.update.release import validate_url
from app.update.service import UpdateService
from app.version import BuildInfo
from scripts.release.inventory import inventory_archive
from scripts.release.update_data import UpdateDataBaseline, generate_update_data
from tests.release.helpers import write_test_archive

_DATA = bytes(range(100))
_ASSET = bytes((index * 13 + 7) % 256 for index in range(300))
_INDEX_SIZE = 20
_PAYLOAD_SIZE = 60
_RANGE_RE = re.compile(r"bytes=([0-9]+)-([0-9]+)")


def _parse_range(header: str | None, total: int) -> tuple[int, int]:
    match = _RANGE_RE.fullmatch(header or "")
    assert match is not None, header
    start, end = (int(part) for part in match.groups())
    assert 0 <= start <= end < total
    return start, end


@dataclass
class _IncrementalServer:
    base: str
    requests: list[tuple[str, str | None]]
    pending_started: threading.Event


@pytest.fixture
def incremental_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[_IncrementalServer]:
    requests: list[tuple[str, str | None]] = []
    pending_started = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append((self.path, self.headers.get("Range")))
            path = self.path.partition("?")[0]
            range_header = self.headers.get("Range")
            if path == "/data":
                self.send_response(302)
                self.send_header("Location", "/ranges?signature=redirect-secret")
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            if path in {"/ranges", "/data-bad-payload", "/data-pending"}:
                start, end = _parse_range(range_header, len(_DATA))
                body = _DATA[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(_DATA)}")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if path == "/data-pending":
                    self.wfile.write(b"\x01")
                    self.wfile.flush()
                    pending_started.set()
                    release.wait(timeout=5)
                    return
                if path == "/data-bad-payload" and start != 0:
                    self.wfile.write(body[:5])
                    self.wfile.flush()
                    release.wait()
                    return
                self.wfile.write(body)
                return
            if path == "/data-200":
                self.send_response(200)
                self.send_header("Content-Length", str(len(_DATA)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(_DATA)
                return
            if path == "/app.zip":
                self.send_response(200)
                self.send_header("Content-Length", str(len(_ASSET)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(_ASSET)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        base = f"http://127.0.0.1:{httpd.server_port}"

        def validate_test_url(url: str) -> str:
            if url.startswith(base + "/") and not url.startswith(base + "/outside"):
                return url
            return validate_url(url)

        monkeypatch.setattr(network_module, "validate_url", validate_test_url)
        monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig())
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        thread = threading.Thread(target=httpd.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield _IncrementalServer(base, requests, pending_started)
        finally:
            release.set()
            httpd.shutdown()
            thread.join()


def _make_prepared(tmp_path: Path, server: _IncrementalServer, *, update_data_url: str | None) -> PreparedUpdate:
    asset = ReleaseAssetSpec(name="app.zip", size=len(_ASSET), sha256="a" * 64)
    manifest = UpdateManifest(
        schema_version=1,
        version="0.3.5",
        min_upgrade_version="0.2.0",
        compatible_releases=[],
        tag="v0.3.5",
        commit="c" * 40,
        updater_protocol=1,
        assets={"windows-x86_64": asset},
        update_data=UpdateDataSpec(
            name="update-data.bin",
            size=len(_DATA),
            sha256="d" * 64,
            format=1,
            index=DigestSpec(size=_INDEX_SIZE, sha256="e" * 64),
        ),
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
    info = UpdateInfo(
        manifest,
        asset,
        f"{server.base}/app.zip",
        "https://example.com/releases/v0.3.5",
        "",
        "0.4.0",
        update_data_url=update_data_url,
    )
    return PreparedUpdate(info, tmp_path / asset.name, tmp_path / "payload", package)


def _pump_until(ready: Callable[[], bool], *, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    timer = QTimer()
    timer.setInterval(10)
    timer.start()
    try:
        while not ready() and time.monotonic() < deadline:
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.WaitForMoreEvents)
    finally:
        timer.stop()
    assert ready(), "Timed out waiting for GUI update operation"


def _finish_download(updater: GuiUpdateController) -> None:
    worker = updater._thread
    assert worker is not None
    _pump_until(lambda: not worker.is_alive() and updater._thread is None)
    worker.join(timeout=1)
    assert not worker.is_alive()
    assert updater._thread is None
    QApplication.processEvents()


@pytest.mark.parametrize("corrupt", [False, True], ids=["incremental", "full-fallback"])
def test_release_to_qt_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, incremental_server: _IncrementalServer, corrupt: bool
) -> None:
    app = QApplication.instance() or QApplication([])
    server = incremental_server
    platform = current_platform_key()
    executable = expected_executable_name()
    old = BuildInfo("0.3.4", "v0.3.4", "b" * 40, 2)
    package = PackageManifest(
        schema_version=1,
        version="0.3.5",
        tag="v0.3.5",
        commit="c" * 40,
        updater_protocol=1,
        executable=executable,
        managed_entries=[executable, "_internal", "package-manifest.json"],
    )
    random_bytes = random.Random(17).randbytes
    unchanged = random_bytes(3 * 1024 * 1024)
    new_exe = random_bytes(1024 * 1024 + 513)
    suffix = ".tar.gz" if platform.startswith("linux-") else ".zip"
    source = tmp_path / f"old{suffix}"
    target = tmp_path / f"app{suffix}"
    for path in (source, target):
        files = {"_internal/runtime": unchanged, executable: new_exe if path == target else b"old"}
        if path == target:
            files["package-manifest.json"] = package.model_dump_json().encode()
        else:
            files["_internal/obsolete"] = b"removed"
            previous = package.model_copy(update={"version": old.version, "tag": old.tag, "commit": old.commit})
            files["package-manifest.json"] = previous.model_dump_json().encode()
        write_test_archive(path, files, modes={executable: 0o755})
    install = tmp_path / "installed"
    inventory, source_package = inventory_archive(source, install)
    baseline = UpdateDataIndex(
        format=1, version=source_package.version, commit=source_package.commit, platforms={platform: inventory}
    )
    full = target.read_bytes()
    asset = ReleaseAssetSpec(name=target.name, size=len(full), sha256=hashlib.sha256(full).hexdigest())
    manifest = UpdateManifest(
        schema_version=1,
        version=package.version,
        tag=package.tag,
        min_upgrade_version="0.2.0",
        compatible_releases=[],
        commit=package.commit,
        updater_protocol=1,
        assets={platform: asset},
    )
    spec = generate_update_data(
        manifest, {platform: target}, [UpdateDataBaseline(index=baseline, previous=True)], output_dir=tmp_path
    )
    manifest.update_data = spec
    data = (tmp_path / spec.name).read_bytes()
    assert spec.index.size < spec.size
    if corrupt:
        data = data[:-1] + bytes([data[-1] ^ 1])
    monkeypatch.setattr(sys.modules[__name__], "_DATA", data)
    monkeypatch.setattr(sys.modules[__name__], "_ASSET", full)
    monkeypatch.setattr(service, "IS_FROZEN", True)
    monkeypatch.setattr(service, "INSTALL_DIR", install)
    monkeypatch.setattr(service.assets, "UPDATE_HELPER", install / executable)
    monkeypatch.setattr(service, "UPDATES_DIR", tmp_path / "updates")
    monkeypatch.setattr(service, "get_build_info", lambda: old)
    updater = GuiUpdateController()
    events: list[DownloadProgress] = []
    updater.progress_changed.connect(events.append)
    try:
        updater._info = UpdateInfo(
            manifest, asset, f"{server.base}/app.zip", "", "", package.version, f"{server.base}/data"
        )
        updater.download()
        _finish_download(updater)
        prepared = updater._prepared
        assert prepared is not None
        assert (prepared.archive_path is not None) == corrupt
        assert prepared.package_manifest == package
        assert (prepared.payload_dir / executable).read_bytes() == new_exe
        assert (prepared.payload_dir / "_internal/runtime").read_bytes() == unchanged
        assert not (prepared.payload_dir / "_internal/obsolete").exists()
        assert (install / executable).read_bytes() == b"old"
        expected: list[tuple[str, str | None]] = [
            (path, f"bytes={start}-{end}")
            for start, end in ((0, spec.index.size - 1), (spec.index.size, spec.size - 1))
            for path in ("/data", "/ranges?signature=redirect-secret")
        ]
        if corrupt:
            expected.append(("/app.zip", None))
        assert server.requests == expected
        phases = [DownloadPhase.INDEX, DownloadPhase.PAYLOAD]
        if corrupt:
            phases.append(DownloadPhase.FULL)
        started = [e.phase for e in events if e.downloaded == 0]
        assert all(actual is expected for actual, expected in zip(started, phases, strict=True))
        assert events[-1].verifying
    finally:
        updater.close()
        app.processEvents()
    assert not prepared.payload_dir.exists()


def test_equal_size_download_phases_keep_their_identity(
    tmp_path: Path, incremental_server: _IncrementalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    updater = GuiUpdateController()
    updater._info = _make_prepared(tmp_path, incremental_server, update_data_url=f"{incremental_server.base}/data").info
    monkeypatch.setattr(updater, "_start_operation", lambda *_args: None)
    clock = iter(range(6))
    monkeypatch.setattr(controller_module, "monotonic", lambda: next(clock))
    events: list[DownloadProgress] = []
    updater.progress_changed.connect(events.append)
    try:
        updater.download()
        phases = (DownloadPhase.INDEX, DownloadPhase.PAYLOAD, DownloadPhase.FULL)
        for phase in phases:
            updater._report_progress(phase, 0, _INDEX_SIZE)
            updater._report_progress(phase, _INDEX_SIZE // 2, _INDEX_SIZE)
            updater._sample_progress()
            updater._report_progress(phase, _INDEX_SIZE, _INDEX_SIZE)
        assert [e.phase for e in events] == [phase for phase in phases for _ in range(3)]
    finally:
        updater.close()
        app.processEvents()


def test_legacy_download_keeps_three_argument_prepare_and_200_full(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, incremental_server: _IncrementalServer
) -> None:
    app = QApplication.instance() or QApplication([])
    server = incremental_server
    prepared = _make_prepared(tmp_path, server, update_data_url=None)
    info = prepared.info
    received = bytearray()

    def prepare(
        _service: UpdateService,
        prepared_info: UpdateInfo,
        chunks: Iterable[memoryview],
        progress: Callable[[DownloadPhase, int, int], None],
    ) -> PreparedUpdate:
        assert prepared_info is info
        progress(DownloadPhase.FULL, 0, prepared_info.asset.size)
        for chunk in chunks:
            received.extend(chunk)
            progress(DownloadPhase.FULL, len(received), prepared_info.asset.size)
        assert bytes(received) == _ASSET
        return prepared

    monkeypatch.setattr(UpdateService, "prepare", prepare)
    updater = GuiUpdateController()
    events: list[DownloadProgress] = []
    updater.progress_changed.connect(events.append)
    try:
        updater._info = info
        updater.download()
        _finish_download(updater)
        assert updater.state is UpdateState.READY
        assert server.requests == [("/app.zip", None)]
        assert events[0] == DownloadProgress(0, len(_ASSET))
        assert events[-1] == DownloadProgress(len(_ASSET), len(_ASSET))
        assert [event for event in events if event.downloaded == 0] == [DownloadProgress(0, len(_ASSET))]
        assert all(event.phase is None for event in events)
    finally:
        updater.close()
        app.processEvents()


def test_failed_partial_range_falls_back_to_idle_full_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, incremental_server: _IncrementalServer
) -> None:
    app = QApplication.instance() or QApplication([])
    server = incremental_server
    prepared = _make_prepared(tmp_path, server, update_data_url=f"{server.base}/data-bad-payload")
    info = prepared.info
    partial = bytearray()
    consumed = threading.Event()
    fallback_reason: UpdateErrorCode | None = None

    def prepare(
        _service: UpdateService,
        prepared_info: UpdateInfo,
        chunks: Iterable[memoryview],
        progress: Callable[[DownloadPhase, int, int], None],
        *,
        fetch_range: Callable[[str, int, int, int], Iterable[memoryview]] | None = None,
    ) -> PreparedUpdate:
        nonlocal fallback_reason
        assert fetch_range is not None
        assert prepared_info.update_data_url is not None
        progress(DownloadPhase.INDEX, 0, _INDEX_SIZE)
        index = b"".join(
            bytes(chunk) for chunk in fetch_range(prepared_info.update_data_url, 0, _INDEX_SIZE, len(_DATA))
        )
        assert index == _DATA[:_INDEX_SIZE]
        progress(DownloadPhase.INDEX, _INDEX_SIZE, _INDEX_SIZE)
        progress(DownloadPhase.PAYLOAD, 0, _PAYLOAD_SIZE)
        try:
            for chunk in fetch_range(prepared_info.update_data_url, _INDEX_SIZE, _PAYLOAD_SIZE, len(_DATA)):
                partial.extend(chunk)
                if len(partial) == 5:
                    consumed.set()
        except UpdateError as exc:
            checkpoint()
            fallback_reason = exc.code
            progress(DownloadPhase.FULL, 0, prepared_info.asset.size)
            full = bytearray()
            for chunk in chunks:
                full.extend(chunk)
                progress(DownloadPhase.FULL, len(full), prepared_info.asset.size)
            assert bytes(full) == _ASSET
            return prepared
        raise AssertionError("Partial range download should have failed")

    monkeypatch.setattr(UpdateService, "prepare", prepare)
    updater = GuiUpdateController()
    events: list[DownloadProgress] = []
    errors: list[LocalizedText] = []
    updater.progress_changed.connect(events.append)
    updater.error_occurred.connect(errors.append)
    try:
        updater._info = info
        updater.download()
        _pump_until(consumed.is_set)
        # Abort only the live payload reply so the idle full download remains usable.
        assert updater._ranges is not None
        reply = updater._ranges.reply
        assert reply is not None
        assert not reply.isFinished()
        reply.abort()
        _finish_download(updater)
        assert fallback_reason is UpdateErrorCode.NETWORK_FAILED
        assert partial == _DATA[_INDEX_SIZE : _INDEX_SIZE + 5]
        assert updater.state is UpdateState.READY
        assert not errors
        assert server.requests == [
            ("/data-bad-payload", f"bytes=0-{_INDEX_SIZE - 1}"),
            ("/data-bad-payload", f"bytes={_INDEX_SIZE}-{_INDEX_SIZE + _PAYLOAD_SIZE - 1}"),
            ("/app.zip", None),
        ]
        assert any(event.total == len(_ASSET) and event.phase is DownloadPhase.FULL for event in events)
        assert events[-1].verifying
        assert events[-1].downloaded == len(_ASSET)
    finally:
        updater.close()
        app.processEvents()


def test_controller_retries_failed_range_with_fresh_transfer_and_redacted_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, incremental_server: _IncrementalServer
) -> None:
    app = QApplication.instance() or QApplication([])
    server = incremental_server
    failed = _make_prepared(tmp_path, server, update_data_url=f"{server.base}/data-200?signature=secret-token")
    retried = replace(failed, info=replace(failed.info, update_data_url=f"{server.base}/ranges"))
    attempts = 0

    def prepare(
        _service: UpdateService,
        prepared_info: UpdateInfo,
        chunks: Iterable[memoryview],
        progress: Callable[[DownloadPhase, int, int], None],
        *,
        fetch_range: Callable[[str, int, int, int], Iterable[memoryview]] | None = None,
    ) -> PreparedUpdate:
        nonlocal attempts
        del chunks
        attempts += 1
        assert fetch_range is not None
        assert prepared_info.update_data_url is not None
        progress(DownloadPhase.INDEX, 0, _INDEX_SIZE)
        index = b"".join(
            bytes(chunk) for chunk in fetch_range(prepared_info.update_data_url, 0, _INDEX_SIZE, len(_DATA))
        )
        assert index == _DATA[:_INDEX_SIZE]
        progress(DownloadPhase.INDEX, _INDEX_SIZE, _INDEX_SIZE)
        return failed if attempts == 1 else retried

    monkeypatch.setattr(UpdateService, "prepare", prepare)
    updater = GuiUpdateController()
    events: list[DownloadProgress] = []
    errors: list[LocalizedText] = []
    updater.progress_changed.connect(events.append)
    updater.error_occurred.connect(errors.append)
    try:
        updater._info = failed.info
        updater.download()
        _finish_download(updater)
        assert updater.state is UpdateState.ERROR
        assert len(errors) == 1
        message = str(errors[0])
        assert message == tr("update.error.unexpected")
        assert "secret-token" not in message
        assert "signature" not in message
        updater._info = retried.info
        updater.download()
        _finish_download(updater)
        assert updater.state is UpdateState.READY
        assert updater._prepared is retried
        assert attempts == 2
        assert len(errors) == 1
        assert server.requests == [
            ("/data-200?signature=secret-token", f"bytes=0-{_INDEX_SIZE - 1}"),
            ("/ranges", f"bytes=0-{_INDEX_SIZE - 1}"),
        ]
        assert events[0] == DownloadProgress(0, _INDEX_SIZE, phase=DownloadPhase.INDEX)
        assert events[-1] == DownloadProgress(_INDEX_SIZE, _INDEX_SIZE, phase=DownloadPhase.INDEX)
    finally:
        updater.close()
        app.processEvents()


def test_abandoned_partial_range_releases_reply_and_full_fallback_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, incremental_server: _IncrementalServer
) -> None:
    app = QApplication.instance() or QApplication([])
    server = incremental_server
    prepared = _make_prepared(tmp_path, server, update_data_url=f"{server.base}/ranges")
    info = prepared.info
    consumed = bytearray()

    def prepare(
        _service: UpdateService,
        prepared_info: UpdateInfo,
        chunks: Iterable[memoryview],
        progress: Callable[[DownloadPhase, int, int], None],
        *,
        fetch_range: Callable[[str, int, int, int], Iterable[memoryview]] | None = None,
    ) -> PreparedUpdate:
        assert fetch_range is not None
        assert prepared_info.update_data_url is not None
        progress(DownloadPhase.INDEX, 0, _INDEX_SIZE)
        index = b"".join(
            bytes(chunk) for chunk in fetch_range(prepared_info.update_data_url, 0, _INDEX_SIZE, len(_DATA))
        )
        assert index == _DATA[:_INDEX_SIZE]
        progress(DownloadPhase.INDEX, _INDEX_SIZE, _INDEX_SIZE)
        progress(DownloadPhase.PAYLOAD, 0, _PAYLOAD_SIZE)
        stream = cast(
            "Generator[memoryview]",
            iter(fetch_range(prepared_info.update_data_url, _INDEX_SIZE, _PAYLOAD_SIZE, len(_DATA))),
        )
        consumed.extend(next(stream))
        stream.close()
        progress(DownloadPhase.FULL, 0, prepared_info.asset.size)
        full = bytearray()
        for chunk in chunks:
            full.extend(chunk)
            progress(DownloadPhase.FULL, len(full), prepared_info.asset.size)
        assert bytes(full) == _ASSET
        return prepared

    monkeypatch.setattr(UpdateService, "prepare", prepare)
    updater = GuiUpdateController()
    errors: list[LocalizedText] = []
    updater.error_occurred.connect(errors.append)
    try:
        updater._info = info
        updater.download()
        _finish_download(updater)
        assert updater.state is UpdateState.READY
        assert not errors
        assert consumed == _DATA[_INDEX_SIZE : _INDEX_SIZE + _PAYLOAD_SIZE]
        assert server.requests == [
            ("/ranges", f"bytes=0-{_INDEX_SIZE - 1}"),
            ("/ranges", f"bytes={_INDEX_SIZE}-{_INDEX_SIZE + _PAYLOAD_SIZE - 1}"),
            ("/app.zip", None),
        ]
    finally:
        updater.close()
        app.processEvents()


def test_closing_during_running_range_stops_without_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, incremental_server: _IncrementalServer
) -> None:
    app = QApplication.instance() or QApplication([])
    server = incremental_server
    prepared = _make_prepared(tmp_path, server, update_data_url=f"{server.base}/data-pending")
    info = prepared.info
    stopped = threading.Event()
    fallback = threading.Event()

    def prepare(
        _service: UpdateService,
        prepared_info: UpdateInfo,
        chunks: Iterable[memoryview],
        progress: Callable[[DownloadPhase, int, int], None],
        *,
        fetch_range: Callable[[str, int, int, int], Iterable[memoryview]] | None = None,
    ) -> PreparedUpdate:
        del chunks
        assert fetch_range is not None
        assert prepared_info.update_data_url is not None
        progress(DownloadPhase.INDEX, 0, _INDEX_SIZE)
        try:
            for _chunk in fetch_range(prepared_info.update_data_url, 0, _INDEX_SIZE, len(_DATA)):
                pass
        except UpdateCancelled:
            with pytest.raises(UpdateCancelled):
                checkpoint()
            stopped.set()
            raise
        fallback.set()
        raise AssertionError("Pending range download should be cancelled")

    monkeypatch.setattr(UpdateService, "prepare", prepare)
    updater = GuiUpdateController()
    errors: list[LocalizedText] = []
    updater.error_occurred.connect(errors.append)
    try:
        updater._info = info
        updater.download()
        _pump_until(server.pending_started.is_set)
        updater.close()
        assert stopped.is_set()
        assert not fallback.is_set()
        assert not errors
        assert all(path != "/app.zip" for path, _ in server.requests)
        QApplication.processEvents()
        assert updater._thread is None
    finally:
        updater.close()
        app.processEvents()


@pytest.mark.parametrize("language", lang.supported_languages)
def test_phase_progress_refreshes_widgets_and_retranslates(language: str) -> None:
    app = QApplication.instance() or QApplication([])
    previous = lang.get_language()
    lang.set_language(language)
    page = AboutPage(QIcon(), lambda: None, on_show_release_notes=lambda _installed: None)
    host = QWidget()
    host.resize(960, 680)
    snapshot = UpdateSnapshot(UpdateState.DOWNLOADING, "1.2.3", "## Changes", "2.0.0")
    dialog = ReleaseNotesDialog(host, snapshot, on_update=lambda: None)
    try:
        page.set_update_state(snapshot)
        dialog.set_update_state(snapshot)
        for view, button in ((page, page.update_card.button), (dialog, dialog.yesButton)):
            view.set_update_progress(DownloadProgress(0, 100, phase=DownloadPhase.INDEX))
            assert view.download_details.phase_label.text() == tr("update.phase.index")
            assert not view.download_details.phase_label.isHidden()
            assert not view.download_details.verifying
            assert button.text() == tr("update.action.downloading")
        page.set_update_progress(DownloadProgress(100, 100, phase=DownloadPhase.INDEX))
        dialog.set_update_progress(DownloadProgress(100, 100, phase=DownloadPhase.INDEX))
        assert page.update_card.button.text() == tr("update.action.verifying")
        assert dialog.status_label.text() == tr("update.state.verifying")
        assert dialog.yesButton.text() == tr("update.action.verifying")
        for view, button in ((page, page.update_card.button), (dialog, dialog.yesButton)):
            view.set_update_progress(DownloadProgress(0, 64, phase=DownloadPhase.PAYLOAD))
            assert view.download_details.phase_label.text() == tr("update.phase.payload")
            assert button.text() == tr("update.action.downloading")
        assert page.update_progress_bar.value() == 0
        assert dialog.progress_bar.value() == 0
        complete = DownloadProgress(64, 64, phase=DownloadPhase.PAYLOAD)
        page.set_update_progress(complete)
        dialog.set_update_progress(complete)
        assert page.update_card.button.text() == tr("update.action.verifying")
        assert dialog.yesButton.text() == tr("update.action.verifying")
        assert page.download_details.verifying
        assert dialog.download_details.verifying
        fallback = DownloadProgress(0, 300, phase=DownloadPhase.FULL)
        page.set_update_progress(fallback)
        dialog.set_update_progress(fallback)
        assert page.update_card.button.text() == tr("update.action.downloading")
        assert dialog.yesButton.text() == tr("update.action.downloading")
        assert page.update_progress_bar.value() == 0
        assert dialog.progress_bar.value() == 0
        assert page.download_details.phase_label.text() == tr("update.phase.full")
        assert dialog.download_details.phase_label.text() == tr("update.phase.full")
        page.set_update_progress(DownloadProgress(0, 100))
        dialog.set_update_progress(DownloadProgress(0, 100))
        assert page.download_details.phase_label.isHidden()
        assert dialog.download_details.phase_label.isHidden()
        page.set_update_progress(fallback)
        dialog.set_update_progress(fallback)
        lang.set_language("en_US" if language != "en_US" else "zh_CN")
        page.retranslate()
        dialog.retranslate()
        assert page.download_details.phase_label.text() == tr("update.phase.full")
        assert dialog.download_details.phase_label.text() == tr("update.phase.full")
        assert page.update_card.button.text() == tr("update.action.downloading")
        assert dialog.yesButton.text() == tr("update.action.downloading")
    finally:
        lang.set_language(previous)
        dialog.deleteLater()
        host.deleteLater()
        page.deleteLater()
        app.processEvents()
