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
        self._last_report = 0.0
        self._counts: dict[str, int] = {}

    def active_generation(self) -> int | None:
        with self._lock:
            return self.generation if self.enabled else None

    @property
    def enabled(self) -> bool:
        return self._secret is not None

    def anonymize(self, account: int) -> str | None:
        secret = self._secret
        if secret is None:
            return None
        return hmac.digest(secret, f"christmas-album:{account}".encode("ascii"), "sha256")[:16].hex()

    def cached_stats(self, *, failed: bool) -> FeedbackStats:
        return FeedbackStats(enabled=self.enabled, dropped=self._dropped, failed=failed, **self._counts)

    def _snapshot(self) -> FeedbackStats:
        try:
            self._counts = self._store.stats()
        except ValueError, OSError:
            self._failed = True
        return self.cached_stats(failed=self._failed)

    def _prepare(self, enabled: bool, clear: bool) -> tuple[FeedbackStats, bytes | None]:
        self._store.close()
        if clear:
            self._store.clear()
            self._counts = {}
            self._dropped = 0
        secret = self._store.initialize()[1] if enabled else None
        self._counts = self._store.stats()
        self._failed = False
        return self.cached_stats(failed=False), secret

    def _configure(
        self, enabled: bool, *, clear: bool = False, persist: Callable[[], bool] | None = None
    ) -> FeedbackStats:
        with self._lock:
            self._secret = None
            self.generation += 1
            future = self._writer.submit(self._prepare, enabled, clear)
        stats, secret = future.result()
        if enabled and persist is not None:
            # Persist on the caller's serial preferences worker, never under the recorder lock.
            saved = False
            try:
                saved = persist()
            finally:
                if not saved:
                    self._writer.submit(self._store.discard_preparation).result()
            if not saved:
                return stats
        with self._lock:
            self._secret = secret
        return stats.model_copy(update={"enabled": enabled})

    def set_enabled(self, enabled: bool, *, persist: Callable[[], bool] | None = None) -> FeedbackStats:
        if not enabled and not self.enabled and not self._failed:
            # Startup already runs on the configuration worker. No writer thread until consent.
            return self._snapshot()
        try:
            return self._configure(enabled, persist=persist)
        except OSError, ValueError:
            if enabled:
                raise
            return self.cached_stats(failed=True)

    def clear(self) -> FeedbackStats:
        return self._configure(self.enabled, clear=True)

    def stats(self) -> FeedbackStats:
        return self._writer.submit(self._snapshot).result()

    def export(self, path: Path) -> FeedbackStats:
        def save() -> FeedbackStats:
            stats = self._snapshot()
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
            was_failed = self._failed
            try:
                self._store.append(event)
            except OSError, ValueError, RuntimeError:
                self.drop()
                self._failed = True
            else:
                self._failed = False
            now = monotonic()
            if (
                self._failed != was_failed
                or now - self._last_report >= 1
                or event.event
                in ("cycle_finished", "cycle_failed", "cycle_cancelled", "run_finished", "run_failed", "run_cancelled")
            ):
                self._last_report = now
                self._on_stats(self._snapshot())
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
