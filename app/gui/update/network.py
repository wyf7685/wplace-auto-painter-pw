from collections.abc import Buffer, Iterator
from queue import SimpleQueue
from typing import cast, override

from PySide6.QtCore import QObject, QUrl, Signal, Slot
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from app.const import UPDATER_NAME
lazy from app.config import GlobalConfig
lazy from app.update import (
    API_VERSION,
    MAX_METADATA_BYTES,
    ReleaseWorkflow,
    UpdateCancelled,
    UpdateErrorCode,
    validate_url,
)

lazy from .proxy import network_proxy

DOWNLOAD_BUFFER_SIZE = 1024 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def create_manager(parent: QObject) -> QNetworkAccessManager:
    manager = QNetworkAccessManager(parent)
    manager.setTransferTimeout(30_000)
    # Re-evaluate proxy exclusions and validate the destination before each hop.
    manager.setRedirectPolicy(QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
    return manager


class _Transfer(QObject):
    def __init__(self, manager: QNetworkAccessManager) -> None:
        super().__init__(manager)
        self.manager = manager
        self.reply: QNetworkReply | None = None
        self._proxy: str | None = None
        self._redirects = 0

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
        self.reply = self.manager.get(request)
        self.reply.setReadBufferSize(DOWNLOAD_BUFFER_SIZE)
        self.reply.readyRead.connect(self._pump)
        self.reply.finished.connect(self._pump)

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
            if code != 200:
                raise UpdateErrorCode.HTTP_STATUS.error(status=code)
            self._consume(reply)
        except Exception as exc:
            self._fail(exc)

    def _consume(self, reply: QNetworkReply) -> None:
        raise NotImplementedError

    def _fail(self, error: Exception) -> None:
        raise NotImplementedError


class Metadata(_Transfer):
    completed = Signal(object)

    def __init__(self, manager: QNetworkAccessManager, workflow: ReleaseWorkflow[object]) -> None:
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

    def _finish(self, result: object) -> None:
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
