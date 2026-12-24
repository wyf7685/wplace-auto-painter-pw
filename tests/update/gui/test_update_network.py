import os
import threading
import time
from collections.abc import Buffer, Callable, Generator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QByteArray, QEventLoop, QTimer
from PySide6.QtNetwork import QNetworkReply
from PySide6.QtWidgets import QApplication

from app.config import GlobalConfig
from app.gui.update import network
from app.update import UpdateCancelled, UpdateError, UpdateErrorCode
from app.update.release import validate_url

_PAYLOAD = bytes(range(251)) * 521 + b"tail"


def _wait_until(ready: Callable[[], bool], *, timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    tick = QTimer()
    tick.setInterval(10)
    tick.start()
    try:
        while not ready() and time.monotonic() < deadline:
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.WaitForMoreEvents)
    finally:
        tick.stop()


def test_qbytearray_exports_live_buffer() -> None:
    data = QByteArray(b"a\x00b")
    snapshot = data.data()
    with memoryview(cast("Buffer", data)) as view:
        assert view.obj is data
        assert view == b"a\x00b"
        view[2] = ord("c")
        assert data.data() == b"a\x00c"
        assert snapshot == b"a\x00b"


@pytest.fixture
def request_paths() -> list[str]:
    return []


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, request_paths: list[str]) -> Iterator[str]:
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            request_paths.append(self.path)
            path = self.path.partition("?")[0]
            if path == "/pending":
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"a")
                release.wait(timeout=5)
                return
            redirects = {"/redirect": "/ok", "/blocked": "/outside", "/loop": "/loop"}
            if path in redirects:
                self.send_response(302)
                self.send_header("Location", redirects[path])
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            if path == "/reply-206":
                self.send_response(206)
                self.send_header("Content-Range", "bytes 0-6/7")
                self.send_header("Content-Length", "7")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b"payload")
                return
            self.send_response(404 if path == "/missing" else 200)
            body = _PAYLOAD if path == "/file" else b"payload"
            self.send_header("Content-Length", "100" if path == "/truncated" else str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        base = f"http://127.0.0.1:{httpd.server_port}"

        def validate_test_url(url: str) -> str:
            # Keep the rejected target observable locally even if validation regresses.
            if url.startswith(base + "/") and url != f"{base}/outside":
                return url
            return validate_url(url)

        monkeypatch.setattr(network, "validate_url", validate_test_url)
        monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig())
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        thread = threading.Thread(target=httpd.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield base
        finally:
            release.set()
            httpd.shutdown()
            thread.join()


@pytest.mark.parametrize(
    ("path", "code", "context"),
    [
        ("redirect", None, None),
        ("blocked", UpdateErrorCode.INVALID_URL, {}),
        ("loop", UpdateErrorCode.INVALID_URL, {}),
        ("missing", UpdateErrorCode.HTTP_STATUS, {"status": 404}),
        ("oversized", UpdateErrorCode.INVALID_MANIFEST, {}),
        ("truncated", UpdateErrorCode.NETWORK_FAILED, {}),
        ("reply-206", UpdateErrorCode.HTTP_STATUS, {"status": 206}),
    ],
)
def test_metadata(
    server: str,
    request_paths: list[str],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    code: UpdateErrorCode | None,
    context: dict[str, int] | None,
) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    monkeypatch.setattr(network, "MAX_METADATA_BYTES", 6 if path == "oversized" else 7)

    def workflow() -> Generator[str, bytes, bytes]:
        first = yield f"{server}/{path}"
        second = yield f"{server}/ok"
        return first + second

    results: list[object] = []
    loop = QEventLoop()
    timer = QTimer(loop)
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)

    def on_completed(result: object) -> None:
        results.append(result)
        loop.quit()

    job = network.Metadata(manager, workflow())
    job.completed.connect(on_completed)
    job.run()
    timer.start(2000)
    if not results:
        loop.exec()
    timer.stop()
    manager.deleteLater()
    assert len(results) == 1
    if code is None:
        assert results == [b"payloadpayload"]
    else:
        assert isinstance(results[0], UpdateError)
        assert results[0].code is code
        assert results[0].context == context
    if path == "blocked":
        assert request_paths == ["/blocked"]
    elif path == "loop":
        assert request_paths == ["/loop"] * 11


@pytest.mark.parametrize("cancel", [False, True])
def test_stream_download(server: str, monkeypatch: pytest.MonkeyPatch, cancel: bool) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    monkeypatch.setattr(network, "DOWNLOAD_BUFFER_SIZE", 8192)
    monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig(proxy="localhost:8080"))
    job = network.Download(manager, f"{server}/file")
    monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig())
    received = bytearray()
    buffers: set[int] = set()
    sizes: list[int] = []
    cancelled = threading.Event()

    def read() -> None:
        try:
            for chunk in job.chunks():
                buffers.add(id(chunk.obj))
                sizes.append(len(chunk))
                received.extend(chunk)
        except UpdateCancelled:
            cancelled.set()

    worker = threading.Thread(target=read)
    worker.start()
    try:
        if not cancel:
            _wait_until(lambda: not worker.is_alive())
            assert not worker.is_alive()
            assert received == _PAYLOAD
            assert len(buffers) == 1
            assert max(sizes) <= 8192
            assert min(sizes) < 8192
    finally:
        job.cancel()
        worker.join(timeout=2)
        manager.deleteLater()
    assert not worker.is_alive()
    assert cancelled.is_set() == cancel


def test_cancel_active_download(server: str) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    job = network.Download(manager, f"{server}/pending")
    received = threading.Event()
    cancelled = threading.Event()

    def read() -> None:
        try:
            for chunk in job.chunks():
                if chunk == b"a":
                    received.set()
        except UpdateCancelled:
            cancelled.set()

    worker = threading.Thread(target=read)
    worker.start()
    try:
        _wait_until(received.is_set)
        assert received.is_set()
        reply = job.reply
        assert reply is not None
        assert not reply.isFinished()
    finally:
        job.cancel()
        worker.join(timeout=2)
        manager.deleteLater()
    assert reply.isFinished()
    assert reply.error() == QNetworkReply.NetworkError.OperationCanceledError
    assert not worker.is_alive()
    assert cancelled.is_set()


def test_full_download_rejects_206(server: str) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    job = network.Download(manager, f"{server}/reply-206")
    received = bytearray()
    errors: list[Exception] = []

    def read() -> None:
        try:
            for chunk in job.chunks():
                received.extend(chunk)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=read)
    worker.start()
    try:
        _wait_until(lambda: not worker.is_alive())
    finally:
        if worker.is_alive():
            job.cancel()
        worker.join(timeout=2)
        manager.deleteLater()
    assert not worker.is_alive()
    assert received == bytearray()
    assert len(errors) == 1
    assert isinstance(errors[0], UpdateError)
    assert errors[0].code is UpdateErrorCode.HTTP_STATUS
    assert errors[0].context == {"status": 206}
