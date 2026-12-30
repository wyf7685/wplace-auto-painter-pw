from collections.abc import Callable

import pytest

from app.gui.config.persistence import SaveIntent, SaveResult
from app.gui.config.validation import ValidationIssue
from app.gui.configuration_actions import ConfigurationActions, Confirmation
from app.gui.runtime import RunMode, RunRequest
from app.gui.update import UpdateState
from app.i18n import tr_lazy

FAILURE = SaveResult((ValidationIssue(None, (), tr_lazy("config.save.unexpected_failure")),))


class Editor:
    def __init__(self) -> None:
        self.dirty = False
        self.reject = False
        self.requests = 0
        self.scope: SaveIntent | None = None
        self.callback: Callable[[SaveResult], None] | None = None

    @property
    def is_busy(self) -> bool:
        return self.callback is not None

    def has_unsaved_changes(self) -> bool:
        return self.dirty

    def request_start(self, callback: Callable[[SaveResult, RunRequest | None], None], *, once: bool) -> None:
        assert not once
        self._request(lambda result: callback(result, RunRequest() if result.success else None), "start")

    def request_save(self, callback: Callable[[SaveResult], None], *, album_only: bool) -> None:
        assert not album_only
        self._request(callback, "all")

    def _request(self, callback: Callable[[SaveResult], None], scope: SaveIntent) -> None:
        assert not self.is_busy
        self.requests += 1
        self.scope = scope
        if self.reject:
            callback(FAILURE)
        else:
            self.callback = callback

    def complete(self, result: SaveResult) -> None:
        callback, self.callback = self.callback, None
        assert callback is not None
        if result.success:
            self.dirty = False
        callback(result)


class Scenario:
    """Record effects at the runtime, updater and interaction boundaries."""

    def __init__(self) -> None:
        self.editor = Editor()
        self.is_running = False
        self.state = UpdateState.READY
        self.restart_inline = False
        self.fail_install = False
        self.effects: list[str] = []
        self.prompt: Callable[[Confirmation], None] | None = None
        self.actions = ConfigurationActions(self.editor, self, self, self)

    def start(self, request: RunRequest) -> bool:
        assert request.mode is RunMode.PAINT
        self.effects.append("start")
        return True

    def stop(self) -> None:
        self.effects.append("stop")

    def install(self) -> None:
        self.effects.append("install")
        self.state = UpdateState.ERROR if self.fail_install else UpdateState.APPLYING
        if self.restart_inline:
            self.actions.restart_for_update()

    def emit_current_state(self) -> None:
        self.effects.append("refresh")

    def confirm_unsaved(self, callback: Callable[[Confirmation], None]) -> None:
        assert self.prompt is None
        self.prompt = callback

    def choose(self, choice: Confirmation) -> None:
        callback, self.prompt = self.prompt, None
        assert callback is not None
        callback(choice)

    def show_busy(self) -> None:
        self.effects.append("busy")

    def show_update_blocked(self) -> None:
        self.effects.append("blocked")

    def show_start_error(self, result: SaveResult) -> None:
        assert result == FAILURE
        self.effects.append("error")

    def show_logs(self, started: bool) -> None:
        self.effects.append("logs" if started else "running")

    def accept_exit(self, source: str) -> None:
        self.effects.append(source)


@pytest.mark.parametrize("manual", [True, False])
def test_save_blocks_conflicting_actions_without_queuing(manual: bool) -> None:
    s = Scenario()
    if manual:
        s.actions.save()
    else:
        s.actions.start()
    s.actions.start()
    s.actions.save()
    s.actions.exit("tray")
    s.actions.install_update()
    assert s.editor.requests == 1
    assert s.editor.scope == ("all" if manual else "start")
    assert s.effects == ["busy", "busy", "busy", "busy", "refresh"]
    s.effects.clear()
    s.editor.complete(SaveResult())
    assert s.effects == ([] if manual else ["start", "logs"])
    s.actions.exit("window")
    assert s.effects[-2:] == ["stop", "window"]


@pytest.mark.parametrize("synchronous", [True, False])
def test_failed_start_reports_save_error_and_allows_retry(synchronous: bool) -> None:
    s = Scenario()
    s.editor.reject = synchronous
    s.actions.start()
    if not synchronous:
        s.editor.complete(FAILURE)
    assert s.effects == ["error"]
    s.editor.reject = False
    s.actions.start()
    s.editor.complete(SaveResult())
    assert s.effects == ["error", "start", "logs"]


def test_exit_keeps_original_source_until_save_succeeds() -> None:
    s = Scenario()
    s.editor.dirty = True
    s.actions.exit("window")
    s.actions.exit("tray")
    s.choose("save")
    assert s.editor.scope == "all"
    assert s.effects == ["busy"]
    s.editor.complete(FAILURE)
    assert s.effects == ["busy"]
    s.actions.exit("tray")
    s.choose("save")
    s.editor.complete(SaveResult())
    assert s.effects == ["busy", "stop", "tray"]


def test_update_blocked_while_running() -> None:
    s = Scenario()
    s.is_running = True
    s.actions.install_update()
    assert s.effects == ["blocked"]


def test_update_waits_for_successful_save_and_restarts_once() -> None:
    s = Scenario()
    s.editor.dirty = True
    s.actions.install_update()
    s.choose("cancel")
    assert s.effects == ["refresh"]
    s.actions.install_update()
    s.choose("save")
    assert s.editor.scope == "all"
    s.editor.complete(FAILURE)
    assert s.effects == ["refresh", "refresh"]
    s.effects.clear()
    s.actions.install_update()
    s.choose("save")
    assert not s.effects
    s.editor.complete(SaveResult())
    assert s.effects == ["install"]
    s.actions.restart_for_update()
    s.actions.restart_for_update()
    assert s.effects == ["install", "stop", "update_restart"]


def test_discard_allows_inline_restart_without_another_prompt() -> None:
    s = Scenario()
    s.editor.dirty = True
    s.restart_inline = True
    s.actions.install_update()
    s.choose("discard")
    assert s.effects == ["install", "stop", "update_restart"]
    assert s.editor.requests == 0
    assert s.prompt is None


def test_failed_install_does_not_authorize_later_exit() -> None:
    s = Scenario()
    s.editor.dirty = True
    s.fail_install = True
    s.actions.install_update()
    s.choose("discard")
    s.actions.exit("window")
    s.choose("cancel")
    assert s.effects == ["install"]
    s.actions.exit("tray")
    s.choose("discard")
    assert s.effects == ["install", "stop", "tray"]
