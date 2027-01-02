import threading
from typing import Literal

from PySide6.QtCore import QObject
lazy import anyio
lazy import anyio.to_thread

from app.exception import ConfigError
from app.i18n import TranslatableEnum
lazy from app.log import logger
lazy from app.wplace import run_painter
lazy from app.wplace.progress import PaintSnapshot

from .signals import TypedSignal, slot


class RuntimeState(TranslatableEnum, tr_prefix="runtime.state"):
    STOPPED = "stopped"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"


type _TerminalState = Literal[RuntimeState.STOPPED, RuntimeState.ERROR]


def runtime_active(state: RuntimeState) -> bool:
    return state in (RuntimeState.RUNNING, RuntimeState.STOPPING)


def can_stop(state: RuntimeState) -> bool:
    return state is RuntimeState.RUNNING


class TaskRuntime(QObject):
    """Own lifecycle transitions on the GUI thread and dispatch a single run at a time."""

    state_changed = TypedSignal[RuntimeState]()
    config_error_occurred = TypedSignal[ConfigError]()
    user_failed = TypedSignal[str]()
    progress_changed = TypedSignal[int, "PaintSnapshot"]()
    _finished = TypedSignal[_TerminalState]()

    def __init__(self) -> None:
        super().__init__()
        self._state = RuntimeState.STOPPED
        self._generation = 0
        self._thread: threading.Thread | None = None
        self._finished.connect(self._finish)

    @property
    def state(self) -> RuntimeState:
        return self._state

    @property
    def generation(self) -> int:
        return self._generation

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
        self._generation += 1
        thread = threading.Thread(target=self._thread_main, args=(self._stop_event,), name="anyio-main", daemon=True)
        try:
            thread.start()
        except RuntimeError:
            logger.exception("Cannot start GUI runtime worker")
            self._set_state(RuntimeState.ERROR)
            return False
        self._thread = thread
        self._set_state(RuntimeState.RUNNING)
        return True

    def stop(self) -> None:
        if can_stop(self._state):
            self._stop_event.set()
            self._set_state(RuntimeState.STOPPING)

    def join(self, timeout: float | None = None) -> None:
        """Wait for the worker only. Qt delivers the terminal state on the GUI thread."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    @slot
    def _finish(self, state: _TerminalState) -> None:
        # Reserve the run until Qt delivery, then allow restart from a terminal callback.
        self._thread = None
        self._set_state(state)

    def _thread_main(self, stop_event: threading.Event) -> None:
        failed = False
        generation = self._generation

        def report(snapshot: PaintSnapshot) -> None:
            self.progress_changed.emit(generation, snapshot)

        async def runner() -> None:
            nonlocal failed

            async def stop_waiter() -> None:
                await anyio.to_thread.run_sync(stop_event.wait, abandon_on_cancel=True)
                tg.cancel_scope.cancel()

            async with anyio.create_task_group() as tg:
                tg.start_soon(stop_waiter)
                try:
                    failed = not await run_painter(self.user_failed.emit, on_progress=report)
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

        state: _TerminalState = RuntimeState.STOPPED
        try:
            anyio.run(runner)
            if failed:
                state = RuntimeState.ERROR
        except Exception:
            logger.exception(
                "GUI background runtime crashed; thread={}, stop_requested={}, painter_failed={}",
                threading.current_thread().name,
                stop_event.is_set(),
                failed,
            )
            state = RuntimeState.ERROR
        finally:
            stop_event.set()
            self._finished.emit(state)
