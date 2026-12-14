import threading

from PySide6.QtCore import QObject, Signal
lazy import anyio
lazy import anyio.to_thread

from app.exception import ConfigError
lazy from app.log import logger
lazy from app.wplace import run_painter


def runtime_active(state: str) -> bool:
    return state in {"running", "stopping"}


def can_stop(state: str) -> bool:
    return state == "running"


class RuntimeSignals(QObject):
    """Signals emitted by TaskRuntime."""

    state_changed = Signal(str)
    config_error_occurred = Signal(ConfigError)
    user_failed = Signal(str)


class TaskRuntime:
    """Run task in a background thread and control it with a stop event."""

    def __init__(self) -> None:
        self._signals = RuntimeSignals()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def signals(self) -> RuntimeSignals:
        return self._signals

    def start(self) -> bool:
        with self._lock:
            if self.is_running:
                return False
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._thread_main, name="anyio-main", daemon=True)
            self._thread.start()
        self.signals.state_changed.emit("running")
        return True

    def stop(self) -> None:
        self._stop_event.set()

    def join(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    def _thread_main(self) -> None:
        failed = False

        async def runner() -> None:
            nonlocal failed

            async def stop_waiter() -> None:
                await anyio.to_thread.run_sync(self._stop_event.wait, abandon_on_cancel=True)
                tg.cancel_scope.cancel()

            async with anyio.create_task_group() as tg:
                tg.start_soon(stop_waiter)
                try:
                    failed = not await run_painter(self.signals.user_failed.emit)
                except ConfigError as exc:
                    # Handle this before the task group wraps it in an exception group.
                    failed = True
                    logger.exception(
                        "Configuration error occurred in GUI runtime; section={}, thread={}, stop_requested={}",
                        exc.section,
                        threading.current_thread().name,
                        self._stop_event.is_set(),
                    )
                    self.signals.config_error_occurred.emit(exc)
                finally:
                    tg.cancel_scope.cancel()

        state = "stopped"
        try:
            anyio.run(runner)
            if failed:
                state = "error"
        except Exception:
            logger.exception(
                "GUI background runtime crashed; thread={}, stop_requested={}, painter_failed={}",
                threading.current_thread().name,
                self._stop_event.is_set(),
                failed,
            )
            state = "error"
        finally:
            self._stop_event.set()
            self.signals.state_changed.emit(state)
            with self._lock:
                self._thread = None
