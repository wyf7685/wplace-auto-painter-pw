import threading
from typing import Literal

from PySide6.QtCore import QObject, Signal, Slot
lazy import anyio
lazy import anyio.to_thread

from app.exception import ConfigError
lazy from app.log import logger
lazy from app.wplace import run_painter

type RuntimeState = Literal["stopped", "running", "stopping", "error"]


def runtime_active(state: RuntimeState) -> bool:
    return state in {"running", "stopping"}


def can_stop(state: RuntimeState) -> bool:
    return state == "running"


class TaskRuntime(QObject):
    """Own lifecycle transitions on the GUI thread; run the painter in a worker."""

    state_changed = Signal(str)
    config_error_occurred = Signal(ConfigError)
    user_failed = Signal(str)
    _finished = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._state: RuntimeState = "stopped"
        self._thread: threading.Thread | None = None
        self._finished.connect(self._finish)

    @property
    def state(self) -> RuntimeState:
        return self._state

    @property
    def is_running(self) -> bool:
        return runtime_active(self._state)

    def _set_state(self, state: RuntimeState) -> None:
        self._state = state
        self.state_changed.emit(state)

    def start(self) -> bool:
        if self.is_running:
            return False
        self._stop_event = threading.Event()
        thread = threading.Thread(target=self._thread_main, args=(self._stop_event,), name="anyio-main", daemon=True)
        try:
            thread.start()
        except RuntimeError:
            logger.exception("Cannot start GUI runtime worker")
            self._set_state("error")
            return False
        self._thread = thread
        self._set_state("running")
        return True

    def stop(self) -> None:
        if can_stop(self._state):
            self._stop_event.set()
            self._set_state("stopping")

    def join(self, timeout: float | None = None) -> None:
        """Wait for the worker only. Qt delivers the terminal state on the GUI thread."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    @Slot(str)
    def _finish(self, state: Literal["stopped", "error"]) -> None:
        # Reserve the run until Qt delivery, then allow restart from a terminal callback.
        self._thread = None
        self._set_state(state)

    def _thread_main(self, stop_event: threading.Event) -> None:
        failed = False

        async def runner() -> None:
            nonlocal failed

            async def stop_waiter() -> None:
                await anyio.to_thread.run_sync(stop_event.wait, abandon_on_cancel=True)
                tg.cancel_scope.cancel()

            async with anyio.create_task_group() as tg:
                tg.start_soon(stop_waiter)
                try:
                    failed = not await run_painter(self.user_failed.emit)
                except ConfigError as exc:
                    # Handle this before the task group wraps it in an exception group.
                    failed = True
                    logger.exception(
                        "Configuration error occurred in GUI runtime; section={}, thread={}, stop_requested={}",
                        exc.section,
                        threading.current_thread().name,
                        stop_event.is_set(),
                    )
                    self.config_error_occurred.emit(exc)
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
                stop_event.is_set(),
                failed,
            )
            state = "error"
        finally:
            stop_event.set()
            self._finished.emit(state)
