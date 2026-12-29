import threading
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, model_validator
from PySide6.QtCore import QObject
lazy import anyio
lazy import anyio.to_thread

from app.exception import ConfigError
from app.i18n import TranslatableEnum
from app.wplace.album import AlbumConfig
lazy from app.log import logger
lazy from app.wplace import run_painter
lazy from app.wplace.album import run_album
lazy from app.wplace.album.feedback import recording
lazy from app.wplace.album.progress import UserRunSnapshot

from .signals import TypedSignal, slot

if TYPE_CHECKING:
    from app.wplace.album.feedback import Feedback


class RunMode(TranslatableEnum, tr_prefix="album.mode"):
    PAINT = "paint"
    COMBINED = "combined"
    ALBUM = "album"


RUN_MODES = tuple(RunMode)


class RunRequest(BaseModel, frozen=True):
    mode: RunMode | Literal["album_once"] = RunMode.PAINT
    album: AlbumConfig | None = None

    @model_validator(mode="after")
    def validate_mode(self) -> RunRequest:
        if (self.mode is RunMode.PAINT) != (self.album is None):
            raise ValueError("Album settings must be supplied exactly for album-enabled modes")
        return self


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
    progress = TypedSignal["UserRunSnapshot"]()
    _progress = TypedSignal[int, "UserRunSnapshot"]()
    _finished = TypedSignal[_TerminalState]()

    def __init__(self) -> None:
        super().__init__()
        self._state = RuntimeState.STOPPED
        self._thread: threading.Thread | None = None
        self._generation = 0
        self.feedback: Feedback | None = None
        self.request = RunRequest()
        self._progress.connect(self._deliver_progress)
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

    @slot
    def _deliver_progress(self, generation: int, snapshot: UserRunSnapshot) -> None:
        if generation == self._generation and self.is_running:
            self.progress.emit(snapshot)

    def start(self, request: RunRequest | None = None) -> bool:
        if self.is_running:
            return False
        self._generation += 1
        self.request = request.model_copy(deep=True) if request else RunRequest()
        self._stop_event = threading.Event()
        thread = threading.Thread(
            target=self._thread_main,
            args=(self._stop_event, self.request, self._generation),
            name="anyio-main",
            daemon=True,
        )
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

    def _thread_main(self, stop_event: threading.Event, request: RunRequest, generation: int) -> None:
        failed = False

        def progress(snapshot: UserRunSnapshot) -> None:
            self._progress.emit(generation, snapshot)

        async def runner() -> None:
            nonlocal failed

            async def stop_waiter() -> None:
                await anyio.to_thread.run_sync(stop_event.wait, abandon_on_cancel=True)
                tg.cancel_scope.cancel()

            async with anyio.create_task_group() as tg:
                tg.start_soon(stop_waiter)
                try:
                    if request.mode in (RunMode.ALBUM, "album_once"):
                        assert request.album is not None
                        failed = not await run_album(
                            request.album,
                            once=request.mode == "album_once",
                            on_user_failed=self.user_failed.emit,
                            on_progress=progress,
                        )
                    else:
                        failed = not await run_painter(self.user_failed.emit, album=request.album, on_progress=progress)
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
            if self.feedback is not None and request.mode is not RunMode.PAINT:
                mode = request.mode.value if isinstance(request.mode, RunMode) else request.mode
                with recording(self.feedback, mode) as run:
                    anyio.run(runner)
                    # The task group's cancel scope consumes the stop request.
                    run.failed = failed
                    run.cancelled = stop_event.is_set()
            else:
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
