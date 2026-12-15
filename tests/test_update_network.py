import os
import threading
from collections.abc import Buffer, Generator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QByteArray
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.config import GlobalConfig
from app.gui.update import network
from app.update.model import UpdateError
from app.update.release import validate_url

_PAYLOAD = bytes(range(251)) * 521 + b"tail"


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
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path in {"/redirect", "/blocked", "/loop"}:
                self.send_response(302)
                self.send_header(
                    "Location", {"/redirect": "/ok", "/blocked": "https://bad.invalid/", "/loop": "/loop"}[self.path]
                )
                self.end_headers()
                return
            self.send_response(404 if self.path == "/missing" else 200)
            if self.path == "/truncated":
                self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(_PAYLOAD if self.path == "/file" else b"payload")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        base = f"http://127.0.0.1:{httpd.server_port}"
        monkeypatch.setattr(
            network, "validate_url", lambda url: url if url.startswith(base + "/") else validate_url(url)
        )
        monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig())
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        thread = threading.Thread(target=httpd.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield base
        finally:
            httpd.shutdown()
            thread.join()


@pytest.mark.parametrize("path", ["redirect", "blocked", "loop", "missing", "oversized", "truncated"])
def test_metadata(server: str, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    monkeypatch.setattr(network, "MAX_METADATA_BYTES", 6 if path == "oversized" else 7)

    def workflow() -> Generator[str, bytes, bytes]:
        first = yield f"{server}/{path}"
        second = yield f"{server}/ok"
        return first + second

    results: list[object] = []
    job = network.Metadata(manager, workflow())
    job.completed.connect(results.append)
    job.run()
    for _ in range(200):
        if results:
            break
        QTest.qWait(10)
    manager.deleteLater()
    assert len(results) == 1
    if path == "redirect":
        assert results == [b"payloadpayload"]
    else:
        assert isinstance(results[0], UpdateError)
        if path == "truncated":
            assert "RemoteHostClosedError (HTTP 200)" in str(results[0])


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
        except InterruptedError:
            cancelled.set()

    worker = threading.Thread(target=read)
    worker.start()
    try:
        if not cancel:
            for _ in range(200):
                if not worker.is_alive():
                    break
                QTest.qWait(10)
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
