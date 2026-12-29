import re
import threading
from collections.abc import Buffer, Iterator
from dataclasses import dataclass
from queue import SimpleQueue
from typing import cast, override

from PySide6.QtCore import QObject, QUrl, Signal, Slot
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from app.const import UPDATER_NAME
lazy from app.config import GlobalConfig
lazy from app.update import (
    API_VERSION,
    MAX_METADATA_BYTES,
    IncrementalErrorCode,
    ReleaseWorkflow,
    UpdateCancelled,
    UpdateErrorCode,
    validate_url,
)

from ..signals import TypedSignal
lazy from .proxy import network_proxy

DOWNLOAD_BUFFER_SIZE = 1024 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CONTENT_RANGE_RE = re.compile(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)", re.IGNORECASE)


def _parse_content_range(value: bytes) -> tuple[int, int, int] | None:
    try:
        text = value.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    match = _CONTENT_RANGE_RE.fullmatch(text)
    if match is None:
        return None
    try:
        start, end, total = (int(part) for part in match.groups())
    except ValueError:
        return None
    if start > end or end >= total:
        return None
    return start, end, total


def create_manager(parent: QObject) -> QNetworkAccessManager:
    manager = QNetworkAccessManager(parent)
    manager.setTransferTimeout(30_000)
    # Re-evaluate proxy exclusions and validate the destination before each hop.
    manager.setRedirectPolicy(QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
    return manager


class _Transfer(QObject):
    expected_status = 200

    def __init__(self, manager: QNetworkAccessManager) -> None:
        super().__init__(manager)
        self.manager = manager
        self.reply: QNetworkReply | None = None
        self._proxy: str | None = None
        self._redirects = 0
        self._validated = False

    def start(self, url: str) -> None:
        try:
            self._proxy = GlobalConfig.load().proxy
            self._get(url)
        except Exception as exc:
            self._fail(exc)

    def _get(self, url: str) -> None:
        target = QUrl(validate_url(url))
        if not target.isValid():
            raise UpdateErrorCode.INVALID_URL.error()
        validate_url(target.toString())
        self.manager.setProxy(network_proxy(url, self._proxy))
        request = QNetworkRequest(target)
        request.setRawHeader(b"User-Agent", UPDATER_NAME.encode("ascii"))
        request.setRawHeader(b"Accept", b"application/vnd.github+json")
        request.setRawHeader(b"X-GitHub-Api-Version", API_VERSION.encode("ascii"))
        request.setRawHeader(b"Accept-Encoding", b"identity")
        self._prepare_request(request)
        self._validated = False
        self.reply = self.manager.get(request)
        self.reply.setReadBufferSize(DOWNLOAD_BUFFER_SIZE)
        self.reply.readyRead.connect(self._pump)
        self.reply.finished.connect(self._pump)

    def _prepare_request(self, request: QNetworkRequest) -> None:
        del request

    def _validate_response(self, reply: QNetworkReply) -> None:
        del reply

    def _unexpected_status(self, status: int) -> Exception:
        return UpdateErrorCode.HTTP_STATUS.error(status=status)

    def _release(self) -> None:
        reply, self.reply = self.reply, None
        if reply is not None:
            if not reply.isFinished():
                reply.abort()
            reply.deleteLater()

    def cancel(self) -> None:
        self._release()
        self.deleteLater()

    @Slot()
    def _pump(self) -> None:
        reply = self.reply
        if reply is None:
            return
        try:
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            error = reply.error()
            if error != QNetworkReply.NetworkError.NoError:
                if status is not None and not (200 <= int(status) < 300):
                    raise UpdateErrorCode.HTTP_STATUS.error(status=int(status))
                raise UpdateErrorCode.NETWORK_FAILED.error()
            if status in _REDIRECT_STATUSES:
                location = reply.attribute(QNetworkRequest.Attribute.RedirectionTargetAttribute)
                if not isinstance(location, QUrl) or location.isEmpty() or self._redirects >= 10:
                    raise UpdateErrorCode.INVALID_URL.error()
                url = reply.url().resolved(location).toString()
                self._redirects += 1
                self._release()
                self._get(url)
                return
            if status is None:
                raise UpdateErrorCode.NETWORK_FAILED.error()
            code = int(status)
            if code != self.expected_status:
                raise self._unexpected_status(code)
            if not self._validated:
                self._validate_response(reply)
                self._validated = True
            self._consume(reply)
        except Exception as exc:
            self._fail(exc)

    def _consume(self, reply: QNetworkReply) -> None:
        raise NotImplementedError

    def _fail(self, error: Exception) -> None:
        raise NotImplementedError


class Metadata[T](_Transfer):
    completed = TypedSignal[T | Exception]()

    def __init__(self, manager: QNetworkAccessManager, workflow: ReleaseWorkflow[T]) -> None:
        super().__init__(manager)
        self._workflow = workflow
        self._data = bytearray()

    def run(self) -> None:
        try:
            url = next(self._workflow)
        except StopIteration as result:
            self._finish(result.value)
        except Exception as exc:
            self._fail(exc)
        else:
            self.start(url)

    @override
    def _consume(self, reply: QNetworkReply) -> None:
        while reply.bytesAvailable():
            if len(self._data) + reply.bytesAvailable() > MAX_METADATA_BYTES:
                raise UpdateErrorCode.INVALID_MANIFEST.error()
            # PySide exposes QByteArray's buffer protocol only in the native binding.
            self._data.extend(memoryview(cast("Buffer", reply.readAll())))
        if not reply.isFinished():
            return
        self._release()
        self._redirects = 0
        try:
            url = self._workflow.send(bytes(self._data))
        except StopIteration as result:
            self._finish(result.value)
            return
        self._data.clear()
        self._get(url)

    @override
    def _fail(self, error: Exception) -> None:
        self._finish(error)

    def _finish(self, result: T | Exception) -> None:
        self.cancel()
        self.completed.emit(result)


class Download(_Transfer):
    _requested = Signal()

    def __init__(self, manager: QNetworkAccessManager, url: str) -> None:
        super().__init__(manager)
        self._url = url
        self._buffer = bytearray(DOWNLOAD_BUFFER_SIZE)
        self._sizes = SimpleQueue[int | Exception | UpdateCancelled | None]()
        self._waiting = False
        self._closed = False
        self._requested.connect(self._request)

    def chunks(self) -> Iterator[memoryview]:
        """Borrow each chunk until the worker requests the next read."""
        with memoryview(self._buffer).toreadonly() as view:
            while True:
                self._requested.emit()
                size = self._sizes.get()
                if size is None:
                    return
                if isinstance(size, BaseException):
                    raise size
                with view[:size] as chunk:
                    yield chunk

    @Slot()
    def _request(self) -> None:
        if self._closed:
            return
        self._waiting = True
        if self.reply is None:
            self.start(self._url)
        elif self.reply.bytesAvailable() or self.reply.isFinished():
            self._pump()

    @override
    def _consume(self, reply: QNetworkReply) -> None:
        if not self._waiting:
            return
        if reply.bytesAvailable():
            self._waiting = False
            size = reply.read(self._buffer, len(self._buffer))
            if size <= 0:
                raise UpdateErrorCode.NETWORK_FAILED.error()
            self._sizes.put(size)
        elif reply.isFinished():
            self._closed = True
            self._release()
            self._sizes.put(None)

    @override
    def _fail(self, error: Exception | UpdateCancelled) -> None:
        if not self._closed:
            self._closed = True
            self._release()
            self._sizes.put(error)

    @override
    def cancel(self) -> None:
        self._fail(UpdateCancelled())
        super().cancel()


@dataclass(slots=True)
class _RangeRequest:
    url: str
    offset: int
    length: int
    total: int
    queue: SimpleQueue[int | Exception | UpdateCancelled | None]
    received: int = 0
    terminal: bool = False

    def finish(self, result: Exception | UpdateCancelled | None) -> None:
        if not self.terminal:
            self.terminal = True
            self.queue.put(result)


class RangeDownload(_Transfer):
    expected_status = 206
    _requested = TypedSignal[_RangeRequest]()
    _abandoned = TypedSignal[_RangeRequest]()

    def __init__(self, manager: QNetworkAccessManager) -> None:
        super().__init__(manager)
        self._buffer = bytearray(DOWNLOAD_BUFFER_SIZE)
        self._lock = threading.Lock()
        # _request owns the Qt reply; _worker_request is set before the worker emits its
        # request signal so cancellation can always unblock a waiting generator.
        self._request: _RangeRequest | None = None
        self._worker_request: _RangeRequest | None = None
        self._waiting = False
        self._closed = False
        self._requested.connect(self._handle_request)
        self._abandoned.connect(self._abandon_request)

    def chunks(self, url: str, offset: int, length: int, total: int) -> Iterator[memoryview]:
        """Stream one exact byte range, borrowing each chunk until the worker requests the next read."""
        if offset < 0 or length <= 0 or total <= 0 or offset + length > total:
            raise IncrementalErrorCode.RANGE_INVALID.error()
        request = _RangeRequest(url, offset, length, total, SimpleQueue())
        with self._lock:
            if self._closed:
                raise UpdateCancelled
            self._worker_request = request
        completed = False
        with memoryview(self._buffer).toreadonly() as view:
            try:
                while True:
                    if self._closed:
                        raise UpdateCancelled
                    self._requested.emit(request)
                    item = request.queue.get()
                    if self._closed:
                        raise UpdateCancelled
                    if item is None:
                        completed = True
                        return
                    if isinstance(item, BaseException):
                        raise item
                    with view[:item] as chunk:
                        yield chunk
            finally:
                with self._lock:
                    if self._worker_request is request:
                        self._worker_request = None
                if not completed and not self._closed:
                    self._abandoned.emit(request)

    @Slot(object)
    def _handle_request(self, request: _RangeRequest) -> None:
        # A failure can be queued while the worker still holds the previous chunk.
        if request.terminal:
            return
        if self._closed:
            request.finish(UpdateCancelled())
            return
        if request is not self._request:
            previous = self._request
            self._release()
            if previous is not None:
                previous.finish(IncrementalErrorCode.RANGE_INVALID.error())
            self._redirects = 0
            self._request = request
            self._waiting = True
            self.start(request.url)
            return
        if self.reply is None:
            return
        self._waiting = True
        if self.reply.bytesAvailable() or self.reply.isFinished():
            self._pump()

    @Slot(object)
    def _abandon_request(self, request: _RangeRequest) -> None:
        request.terminal = True
        if self._request is request:
            self._request = None
            self._waiting = False
            self._release()

    @override
    def _prepare_request(self, request: QNetworkRequest) -> None:
        active = self._request
        if active is None:
            raise IncrementalErrorCode.RANGE_INVALID.error()
        end = active.offset + active.length - 1
        request.setRawHeader(b"Range", f"bytes={active.offset}-{end}".encode("ascii"))

    @override
    def _validate_response(self, reply: QNetworkReply) -> None:
        active = self._request
        if active is None:
            raise IncrementalErrorCode.RANGE_INVALID.error()
        parsed = _parse_content_range(bytes(reply.rawHeader("Content-Range").data()))
        if parsed != (active.offset, active.offset + active.length - 1, active.total):
            raise IncrementalErrorCode.RANGE_INVALID.error()
        content_length = bytes(reply.rawHeader("Content-Length").data())
        try:
            declared = int(content_length.decode("ascii").strip())
        except UnicodeDecodeError, ValueError:
            raise IncrementalErrorCode.RANGE_INVALID.error() from None
        if declared != active.length:
            raise IncrementalErrorCode.RANGE_INVALID.error()

    @override
    def _consume(self, reply: QNetworkReply) -> None:
        if not self._waiting:
            return
        request = self._request
        if request is None:
            return
        if reply.bytesAvailable():
            remaining = request.length - request.received
            available = reply.bytesAvailable()
            if remaining <= 0 or available > remaining:
                raise IncrementalErrorCode.RANGE_INVALID.error()
            self._waiting = False
            size = reply.read(self._buffer, min(len(self._buffer), remaining))
            if size <= 0:
                raise IncrementalErrorCode.RANGE_INVALID.error()
            request.received += size
            request.queue.put(size)
        elif reply.isFinished():
            if request.received != request.length:
                raise IncrementalErrorCode.RANGE_INVALID.error()
            self._waiting = False
            self._request = None
            self._release()
            request.finish(None)

    @override
    def _unexpected_status(self, status: int) -> Exception:
        if status == 200:
            return IncrementalErrorCode.RANGE_UNSUPPORTED.error()
        return super()._unexpected_status(status)

    @override
    def _fail(self, error: Exception) -> None:
        request = self._request
        self._request = None
        self._waiting = False
        self._release()
        if request is not None:
            request.finish(error)

    @override
    def cancel(self) -> None:
        self._closed = True
        request = self._request
        self._request = None
        self._waiting = False
        with self._lock:
            worker_request = self._worker_request
        self._release()
        if request is not None:
            request.finish(UpdateCancelled())
        if worker_request is not None and worker_request is not request:
            worker_request.finish(UpdateCancelled())
        super().cancel()
