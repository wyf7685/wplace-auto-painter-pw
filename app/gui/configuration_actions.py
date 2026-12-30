from collections.abc import Callable
from typing import Literal, Protocol

lazy from app.log import logger

lazy from .config import SaveResult
lazy from .runtime import RunRequest
lazy from .update import UpdateState

type Confirmation = Literal["save", "discard", "cancel"]
type Action = Literal["start", "save", "save_album", "exit", "update"]


class Editor(Protocol):
    @property
    def is_busy(self) -> bool: ...
    def has_unsaved_changes(self) -> bool: ...
    def request_save(self, callback: Callable[[SaveResult], None], *, album_only: bool) -> None: ...
    def request_start(self, callback: Callable[[SaveResult, RunRequest | None], None], *, once: bool) -> None: ...


class Runtime(Protocol):
    @property
    def is_running(self) -> bool: ...
    def start(self, request: RunRequest) -> bool: ...
    def stop(self) -> None: ...


class Updater(Protocol):
    @property
    def state(self) -> UpdateState: ...
    def install(self) -> None: ...
    def emit_current_state(self) -> None: ...


class Interaction(Protocol):
    def confirm_unsaved(self, callback: Callable[[Confirmation], None]) -> None: ...
    def show_busy(self) -> None: ...
    def show_update_blocked(self) -> None: ...
    def show_start_error(self, result: SaveResult) -> None: ...
    def show_logs(self, started: bool) -> None: ...
    def accept_exit(self, source: str) -> None: ...


class ConfigurationActions:
    """Serialize user intents across non-blocking prompts and editor saves."""

    def __init__(self, editor: Editor, runtime: Runtime, updater: Updater, interaction: Interaction) -> None:
        self._editor = editor
        self._runtime = runtime
        self._updater = updater
        self._ui = interaction
        self._pending: Action | Literal["restart", "exiting"] | None = None

    def start(self) -> None:
        self._request("start")

    def start_album_once(self) -> None:
        self._request("start", once=True)

    def save_album(self) -> None:
        self._request("save_album")

    def save(self) -> None:
        self._request("save")

    def exit(self, source: str) -> None:
        logger.info("GUI exit requested; source={}, update_preapproved=False", source)
        self._request("exit", source)

    def install_update(self) -> None:
        if self._runtime.is_running:
            self._ui.show_update_blocked()
            return
        self._request("update")

    def _request(self, action: Action, source: str = "", *, once: bool = False) -> None:
        if self._pending is not None or self._editor.is_busy or (action == "start" and self._runtime.is_running):
            if action == "exit":
                logger.info("GUI exit blocked by configuration operation; source={}", source)
            self._ui.show_busy()
            if action == "update":
                self._updater.emit_current_state()
            return

        # A rejected save can invoke its callback before request_save returns.
        self._pending = action

        def prepared(result: SaveResult, request: RunRequest | None) -> None:
            self._pending = None
            if not result.success:
                self._ui.show_start_error(result)
                return
            assert request is not None
            self._ui.show_logs(self._runtime.start(request))

        def saved(result: SaveResult) -> None:
            self._finish(action, source, result.success)

        def confirmed(choice: Confirmation) -> None:
            if choice == "save":
                self._editor.request_save(saved, album_only=action == "save_album")
            else:
                self._finish(action, source, choice == "discard")

        if action == "start":
            self._editor.request_start(prepared, once=once)
        elif action in {"save", "save_album"}:
            confirmed("save")
        elif self._editor.has_unsaved_changes():
            self._ui.confirm_unsaved(confirmed)
        else:
            self._finish(action, source, True)

    def _finish(self, action: Action, source: str, accepted: bool) -> None:
        self._pending = None
        if not accepted:
            if action == "exit":
                logger.info("GUI exit blocked by unsaved configuration; source={}", source)
            elif action == "update":
                self._updater.emit_current_state()
            return

        if action == "exit":
            self._accept_exit(source)
        elif action == "update":
            # install() may emit restart_requested synchronously on the GUI thread.
            self._pending = "restart"
            try:
                self._updater.install()
            finally:
                if self._updater.state is not UpdateState.APPLYING:
                    self.update_failed()

    def update_failed(self) -> None:
        if self._pending == "restart":
            self._pending = None

    def restart_for_update(self) -> None:
        if self._pending == "restart" and self._updater.state is UpdateState.APPLYING:
            logger.info("GUI exit requested; source=update_restart, update_preapproved=True")
            self._accept_exit("update_restart")

    def _accept_exit(self, source: str) -> None:
        self._pending = "exiting"
        logger.info("GUI exit accepted; source={}; stopping runtime and quitting application", source)
        self._runtime.stop()
        self._ui.accept_exit(source)
