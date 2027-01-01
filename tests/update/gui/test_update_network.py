import os
import re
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
from app.log import logger
from app.update import IncrementalError, IncrementalErrorCode, UpdateCancelled, UpdateError, UpdateErrorCode
from app.update.release import ReleaseRequest, validate_url

_PAYLOAD = bytes(range(251)) * 521 + b"tail"
_RANGE_RE = re.compile(r"bytes=([0-9]+)-([0-9]+)")


def _parse_requested_range(header: str | None, total: int) -> tuple[int, int]:
    match = _RANGE_RE.fullmatch(header or "")
    assert match is not None, header
    start, end = (int(part) for part in match.groups())
    assert 0 <= start <= end < total
    return start, end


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
def range_headers() -> list[tuple[str, str | None]]:
    return []


@pytest.fixture
def server(
    monkeypatch: pytest.MonkeyPatch,
    request_paths: list[str],
    range_headers: list[tuple[str, str | None]],
) -> Iterator[str]:
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            request_paths.append(self.path)
            path = self.path.partition("?")[0]
            range_header = self.headers.get("Range")
            if range_header is not None:
                range_headers.append((path, range_header))
            if path == "/pending":
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"a")
                release.wait(timeout=5)
                return
            if path in {"/limited", "/denied"}:
                self.send_response(403)
                if path == "/limited":
                    body = b'{"message":"API rate limit exceeded for private-address"}'
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("X-GitHub-Request-Id", "123A:45BC:6DEF:123456:ABCDEF01")
                    self.send_header("X-RateLimit-Limit", "60")
                    self.send_header("X-RateLimit-Remaining", "0")
                    self.send_header("X-RateLimit-Reset", "1798761600")
                    self.send_header("Retry-After", "120")
                else:
                    body = b"<html>private-body</html>"
                    self.send_header("Content-Type", "text/html; private-param")
                    self.send_header("X-GitHub-Request-Id", "private-id")
                    self.send_header("X-RateLimit-Limit", "private-limit")
                    self.send_header("Retry-After", "private-retry")
                self.send_header("Set-Cookie", "session=private-cookie")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            redirects = {
                "/redirect": "/ok",
                "/asset": "/denied?signature=private-redirect",
                "/blocked": "/outside",
                "/loop": "/loop",
                "/range-redirect": "/ranged?signature=redirect-secret",
                "/range-blocked": "/outside",
                "/range-loop": "/range-loop",
            }
            if path in redirects:
                self.send_response(302)
                self.send_header("Location", redirects[path])
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            if path == "/range-pending":
                start, end = _parse_requested_range(range_header, len(_PAYLOAD))
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(_PAYLOAD)}")
                self.send_header("Content-Length", str(length))
                self.end_headers()
                self.wfile.write(b"a")
                self.wfile.flush()
                release.wait(timeout=5)
                return
            range_routes = {
                "/ranged",
                "/range-partial",
                "/range-bad-start",
                "/range-bad-total",
                "/range-oversized-number",
                "/range-bad-length",
                "/range-missing-length",
            }
            if path in range_routes:
                start, end = _parse_requested_range(range_header, len(_PAYLOAD))
                body = _PAYLOAD[start : end + 1]
                content_range = f"bytes {start}-{end}/{len(_PAYLOAD)}"
                content_length = len(body)
                if path == "/range-bad-start":
                    content_range = f"bytes {start + 1}-{end + 1}/{len(_PAYLOAD)}"
                elif path == "/range-bad-total":
                    content_range = f"bytes {start}-{end}/{len(_PAYLOAD) + 1}"
                elif path == "/range-oversized-number":
                    content_range = f"bytes {start}-{end}/{'9' * 5000}"
                elif path == "/range-bad-length":
                    content_length = len(body) + 1
                self.send_response(206)
                self.send_header("Content-Range", content_range)
                if path != "/range-missing-length":
                    self.send_header("Content-Length", str(content_length))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body[:5] if path == "/range-partial" else body)
                return
            if path == "/range-200":
                self.send_response(200)
                self.send_header("Content-Length", str(len(_PAYLOAD)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(_PAYLOAD)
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

    def workflow() -> Generator[ReleaseRequest, bytes, bytes]:
        first = yield ReleaseRequest("latest", f"{server}/{path}")
        second = yield ReleaseRequest("manifest", f"{server}/ok")
        return first + second

    results: list[bytes | Exception] = []
    loop = QEventLoop()
    timer = QTimer(loop)
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)

    def on_completed(result: bytes | Exception) -> None:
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


@pytest.fixture
def network_warnings() -> Iterator[list[str]]:
    messages: list[str] = []
    sink = logger.add(messages.append, level="WARNING", format="{message}", filter="app.gui.update.network")
    try:
        yield messages
    finally:
        logger.remove(sink)


def test_metadata_failure_logs_current_stage_and_safe_rate_limit(server: str, network_warnings: list[str]) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)

    def workflow() -> Generator[ReleaseRequest, bytes, bytes]:
        yield ReleaseRequest("latest", f"{server}/redirect")
        return (yield ReleaseRequest("manifest", f"{server}/limited?signature=private-query"))

    results: list[bytes | Exception] = []
    job = network.Metadata(manager, workflow())
    job.completed.connect(results.append)
    try:
        job.run()
        _wait_until(lambda: bool(results))
    finally:
        manager.deleteLater()
    assert len(results) == 1
    assert isinstance(results[0], UpdateError)
    assert results[0].context == {"status": 403}
    (message,) = network_warnings
    assert "stage=manifest" in message
    assert "initial_host=127.0.0.1, host=127.0.0.1, redirects=0, proxy=direct" in message
    assert "status=403, expected=200" in message
    assert "X-GitHub-Request-Id=123A:45BC:6DEF:123456:ABCDEF01" in message
    assert "X-RateLimit-Limit=60" in message
    assert "X-RateLimit-Remaining=0" in message
    assert "X-RateLimit-Reset=1798761600" in message
    assert "Retry-After=120" in message
    assert "reason=api_rate_limit" in message
    assert "private" not in message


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


def _collect_range(
    job: network.RangeDownload, url: str, offset: int, length: int, total: int
) -> tuple[bytes, Exception | UpdateCancelled | None, set[int], list[int]]:
    received = bytearray()
    errors: list[Exception | UpdateCancelled] = []
    buffers: set[int] = set()
    sizes: list[int] = []

    def read() -> None:
        try:
            for chunk in job.chunks(url, offset, length, total):
                buffers.add(id(chunk.obj))
                sizes.append(len(chunk))
                received.extend(chunk)
        except (Exception, UpdateCancelled) as exc:
            errors.append(exc)

    worker = threading.Thread(target=read)
    worker.start()
    try:
        _wait_until(lambda: not worker.is_alive())
        assert not worker.is_alive(), "Range download timed out"
    finally:
        if worker.is_alive():
            job.cancel()
        worker.join(timeout=2)
    return bytes(received), errors[0] if errors else None, buffers, sizes


def test_range_failure_logs_stage_across_redirects_without_secrets(server: str, network_warnings: list[str]) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    job = network.RangeDownload(manager)
    try:
        for offset, stage in ((0, "index"), (50, "payload")):
            _, failure, _, _ = _collect_range(job, f"{server}/asset?signature=private-query", offset, 50, 100)
            assert isinstance(failure, UpdateError)
            assert failure.context == {"status": 403}
            (message,) = network_warnings
            assert f"stage={stage}" in message
            assert "redirects=1" in message
            assert "status=403, expected=206" in message
            assert "content_type=text/html" in message
            assert "private" not in message
            network_warnings.clear()
    finally:
        job.cancel()
        manager.deleteLater()


@pytest.mark.parametrize("path", ["/ranged?signature=secret", "/range-redirect?signature=secret"])
def test_range_download_matches_content_range_and_preserves_range_across_redirect(
    server: str,
    request_paths: list[str],
    range_headers: list[tuple[str, str | None]],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    monkeypatch.setattr(network, "DOWNLOAD_BUFFER_SIZE", 64)
    job = network.RangeDownload(manager)
    offset, length = 37, 1000
    try:
        data, error, buffers, sizes = _collect_range(job, f"{server}{path}", offset, length, len(_PAYLOAD))
        assert error is None
        assert data == _PAYLOAD[offset : offset + length]
        assert len(buffers) == 1
        assert max(sizes) <= 64
        assert min(sizes) < 64
        expected_range = f"bytes={offset}-{offset + length - 1}"
        assert all(header == expected_range for _, header in range_headers)
        if path == "/range-redirect?signature=secret":
            assert request_paths == ["/range-redirect?signature=secret", "/ranged?signature=redirect-secret"]
        else:
            assert request_paths == [path]
    finally:
        job.cancel()
        manager.deleteLater()


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("/range-200?signature=private-token", IncrementalErrorCode.RANGE_UNSUPPORTED),
        ("/range-bad-start", IncrementalErrorCode.RANGE_INVALID),
        ("/range-bad-total", IncrementalErrorCode.RANGE_INVALID),
        ("/range-oversized-number", IncrementalErrorCode.RANGE_INVALID),
        ("/range-bad-length", IncrementalErrorCode.RANGE_INVALID),
        ("/range-missing-length", IncrementalErrorCode.RANGE_INVALID),
    ],
)
def test_range_download_rejects_wrong_status_or_identity(server: str, path: str, code: IncrementalErrorCode) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    job = network.RangeDownload(manager)
    try:
        data, failure, _, _ = _collect_range(job, f"{server}{path}", 10, 100, len(_PAYLOAD))
        assert data == b""
        assert isinstance(failure, IncrementalError)
        assert not isinstance(failure, UpdateError)
        assert failure.code is code
        assert "private-token" not in str(failure)
        assert "signature" not in str(failure)
    finally:
        job.cancel()
        manager.deleteLater()


@pytest.mark.parametrize("path", ["/range-blocked?signature=private-token", "/range-loop"])
def test_range_download_rejects_untrusted_or_looping_redirect(server: str, request_paths: list[str], path: str) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    job = network.RangeDownload(manager)
    try:
        data, failure, _, _ = _collect_range(job, f"{server}{path}", 0, 50, len(_PAYLOAD))
        assert data == b""
        assert isinstance(failure, UpdateError)
        assert failure.code is UpdateErrorCode.INVALID_URL
        assert failure.context == {}
        assert "private-token" not in str(failure)
        if path == "/range-loop":
            assert request_paths == ["/range-loop"] * 11
        else:
            assert request_paths == [path]
    finally:
        job.cancel()
        manager.deleteLater()


def test_range_download_queues_failure_while_chunk_is_held(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    job = network.RangeDownload(manager)
    url = f"{server}/range-pending"
    first = threading.Event()
    resume = threading.Event()
    starts: list[str] = []
    start = job.start

    def record_start(url: str) -> None:
        starts.append(url)
        start(url)

    monkeypatch.setattr(job, "start", record_start)
    data = bytearray()
    errors: list[Exception | UpdateCancelled] = []

    def read() -> None:
        try:
            for chunk in job.chunks(url, 10, 100, len(_PAYLOAD)):
                first.set()
                resume.wait()
                data.extend(chunk)
        except (Exception, UpdateCancelled) as exc:
            errors.append(exc)

    worker = threading.Thread(target=read)
    worker.start()
    try:
        _wait_until(first.is_set)
        assert first.is_set()
        # Abort the live reply, not the job, so the worker must receive the queued network error.
        reply = job.reply
        assert reply is not None
        assert not reply.isFinished()
        reply.abort()
        _wait_until(lambda: job.reply is None)
        assert job.reply is None
        resume.set()
        _wait_until(lambda: not worker.is_alive())
        assert not worker.is_alive()
        QApplication.processEvents()
        assert starts == [url]
    finally:
        resume.set()
        job.cancel()
        worker.join(timeout=2)
        manager.deleteLater()
    assert data == b"a"
    assert len(errors) == 1
    assert isinstance(errors[0], UpdateError)
    assert errors[0].code is UpdateErrorCode.NETWORK_FAILED
    assert errors[0].context == {}


def test_range_download_rejects_truncated_response(server: str) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    job = network.RangeDownload(manager)
    offset, length = 10, 100
    try:
        data, failure, _, _ = _collect_range(job, f"{server}/range-partial", offset, length, len(_PAYLOAD))
        # The disconnect can reach Qt before the worker receives any bytes.
        assert _PAYLOAD[offset : offset + 5].startswith(data)
        # Either Qt reports the disconnect or the range reader rejects the short response.
        if isinstance(failure, UpdateError):
            assert failure.code is UpdateErrorCode.NETWORK_FAILED
            assert failure.context == {}
        else:
            assert isinstance(failure, IncrementalError)
            assert failure.code is IncrementalErrorCode.RANGE_INVALID
        assert job.reply is None
    finally:
        job.cancel()
        manager.deleteLater()


def test_range_download_retry_after_failure_and_no_signed_url_leak(server: str) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    job = network.RangeDownload(manager)
    try:
        data, failure, _, _ = _collect_range(job, f"{server}/range-200?signature=secret-token", 0, 50, len(_PAYLOAD))
        assert data == b""
        assert isinstance(failure, IncrementalError)
        assert failure.code is IncrementalErrorCode.RANGE_UNSUPPORTED
        assert "secret-token" not in str(failure)
        assert "signature" not in str(failure)
        data, failure, _, _ = _collect_range(job, f"{server}/ranged", 10, 50, len(_PAYLOAD))
        assert failure is None
        assert data == _PAYLOAD[10:60]
    finally:
        job.cancel()
        manager.deleteLater()


@pytest.mark.parametrize(
    ("offset", "length", "total"),
    [(-1, 1, 10), (0, 0, 10), (0, 11, 10), (0, 1, 0)],
)
def test_range_download_rejects_invalid_request(offset: int, length: int, total: int) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    job = network.RangeDownload(manager)
    try:
        with pytest.raises(IncrementalError) as raised:
            list(job.chunks("https://example.com/data", offset, length, total))
        assert raised.value.code is IncrementalErrorCode.RANGE_INVALID
    finally:
        job.cancel()
        manager.deleteLater()


def test_cancel_active_range_download(server: str) -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    job = network.RangeDownload(manager)
    received = threading.Event()
    cancelled = threading.Event()

    def read() -> None:
        try:
            for chunk in job.chunks(f"{server}/range-pending", 0, 50, len(_PAYLOAD)):
                if chunk:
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


def test_cancel_range_before_iteration_runs_offline() -> None:
    app = QApplication.instance() or QApplication([])
    manager = network.create_manager(app)
    job = network.RangeDownload(manager)
    job.cancel()
    with pytest.raises(UpdateCancelled):
        list(job.chunks("https://example.com/data", 0, 1, 1))
    manager.deleteLater()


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
