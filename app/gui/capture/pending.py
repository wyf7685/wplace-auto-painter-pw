from pathlib import Path
from threading import Event, Lock
from uuid import uuid4

from app.log import logger


class PendingImage:
    """Transfer a closed file from the worker to the draft, or discard it on cancellation."""

    def __init__(self) -> None:
        self.cancelled = Event()
        self._lock = Lock()
        self._path: Path | None = None

    def stage(self, directory: Path, data: bytes) -> bool:
        if self.cancelled.is_set():
            return False
        target = directory / f"{uuid4()}.png"
        stream = target.open("xb")
        try:
            with stream:
                stream.write(data)
            # Cancellation must not block on I/O or try to unlink an open Windows file.
            with self._lock:
                if not self.cancelled.is_set():
                    self._path = target
                    return True
        except OSError:
            target.unlink(missing_ok=True)
            raise
        target.unlink(missing_ok=True)
        return False

    def take(self) -> Path | None:
        with self._lock:
            path, self._path = self._path, None
            return path

    def cancel(self) -> None:
        self.cancelled.set()
        if path := self.take():
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.exception("Cannot discard cancelled template")
