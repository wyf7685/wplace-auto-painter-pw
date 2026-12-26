from collections.abc import Callable
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic
lazy import hmac
lazy from concurrent.futures import ThreadPoolExecutor

from .model import Event, FeedbackStats
lazy from .storage import FeedbackStore


class Feedback:
    """Control operations run off the GUI thread. Album tasks never wait for disk I/O."""

    def __init__(self, root: Path, on_stats: Callable[[FeedbackStats], None]) -> None:
        self._store = FeedbackStore(root)
        self._on_stats = on_stats
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="album-feedback")
        self._slots = BoundedSemaphore(512)
        self._lock = Lock()
        self._secret: bytes | None = None
        self._closed = False
        self.generation = 0
        self._failed = False
        self._dropped = 0
        self._last_flush = 0.0

    @property
    def enabled(self) -> bool:
        return self._secret is not None

    def anonymize(self, account: int) -> str | None:
        secret = self._secret
        if secret is None:
            return None
        return hmac.digest(secret, f"christmas-album:{account}".encode("ascii"), "sha256")[:16].hex()

    def _snapshot(self) -> FeedbackStats:
        try:
            counts = self._store.stats()
        except ValueError, OSError:
            return FeedbackStats(enabled=self.enabled, dropped=self._dropped, failed=True)
        return FeedbackStats(enabled=self.enabled, dropped=self._dropped, failed=self._failed, **counts)

    def _configure(self, enabled: bool, clear: bool) -> FeedbackStats:
        self._store.close()
        if clear:
            self._store.clear()
            self._dropped = 0
        secret = self._store.initialize()[1] if enabled else None
        self._failed = False
        stats = self._snapshot()
        self._secret = secret
        return stats.model_copy(update={"enabled": enabled})

    def set_enabled(self, enabled: bool) -> FeedbackStats:
        if not enabled and not self.enabled and not self._failed:
            # Startup already runs on the configuration worker. No writer thread until consent.
            return self._snapshot()
        with self._lock:
            self._secret = None
            self.generation += 1
            future = self._writer.submit(self._configure, enabled, False)
        try:
            return future.result()
        except OSError, ValueError:
            if enabled:
                raise
            return FeedbackStats(failed=True)

    def clear(self) -> FeedbackStats:
        with self._lock:
            enabled = self.enabled
            self._secret = None
            self.generation += 1
            future = self._writer.submit(self._configure, enabled, True)
        return future.result()

    def _flush(self) -> FeedbackStats:
        self._store.flush()
        self._last_flush = monotonic()
        return self._snapshot()

    def stats(self) -> FeedbackStats:
        try:
            return self._writer.submit(self._flush).result()
        except OSError, ValueError:
            return FeedbackStats(enabled=self.enabled, failed=True)

    def export(self, path: Path) -> FeedbackStats:
        def save() -> FeedbackStats:
            stats = self._flush()
            self._store.export(path)
            return stats

        return self._writer.submit(save).result()

    def drop(self) -> None:
        with self._lock:
            self._dropped += 1

    def record(self, event: Event, generation: int) -> None:
        with self._lock:
            if self._closed or not self.enabled or generation != self.generation:
                return
            if not self._slots.acquire(blocking=False):
                self._dropped += 1
                return
            self._writer.submit(self._write, event)

    def _write(self, event: Event) -> None:
        try:
            self._store.append(event)
            if (
                event.event in ("cycle_finished", "cycle_failed", "cycle_cancelled")
                or monotonic() - self._last_flush >= 1
            ):
                self._on_stats(self._flush())
        except OSError, ValueError, RuntimeError:
            self.drop()
            if not self._failed:
                self._failed = True
                self._on_stats(FeedbackStats(enabled=self.enabled, dropped=self._dropped, failed=True))
        finally:
            self._slots.release()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._secret = None
        self._writer.shutdown(wait=True)
        try:
            self._store.close()
        except OSError:
            self._failed = True
