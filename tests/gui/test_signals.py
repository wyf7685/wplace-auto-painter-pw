import os
from collections.abc import Callable
from enum import StrEnum
from threading import Thread, get_ident
from typing import TYPE_CHECKING, assert_type

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, Qt
from PySide6.QtWidgets import QApplication

from app.gui.signals import BoundSignal, TypedSignal, slot


class _Source(QObject):
    changed = TypedSignal[int, "_State"]()
    format_requested = TypedSignal[str, bool, Callable[[str], str]]()


class _State(StrEnum):
    READY = "ready"


class _Relay(QObject):
    changed = TypedSignal[int, _State]()

    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[int, _State, int]] = []

    @slot
    def record(self, number: int, state: _State) -> None:
        self.events.append((number, state, get_ident()))

    @slot
    def clear(self) -> None:
        self.events.clear()


if TYPE_CHECKING:
    from app.gui.config.editor import ConfigEditorWidget
    from app.gui.config.session import SavedAccount
    from app.gui.progress import PaintStatusPage
    from app.gui.runtime import TaskRuntime
    from app.gui.shell import MainWindow
    from app.gui.update.controller import GuiUpdateController
    from app.gui.update.network import Metadata
    from app.i18n import LocalizedText
    from app.wplace.progress import PaintSnapshot

    # Each ignore expects one diagnostic. If a signature widens, ty reports an unused ignore.
    def _check_signal_types(source: _Source, relay: _Relay, other: BoundSignal[int, bool]) -> None:
        def reversed_slot(state: _State, number: int) -> None: ...

        source.changed.emit(1, _State.READY)
        source.changed.connect(relay.record)
        source.changed.disconnect(relay.record)
        source.changed.emit("1", _State.READY)  # ty: ignore[invalid-argument-type]
        source.changed.emit(1, "ready")  # ty: ignore[invalid-argument-type]
        source.changed.emit(1)  # ty: ignore[missing-argument]
        source.changed.emit(1, _State.READY, 2)  # ty: ignore[too-many-positional-arguments]
        source.changed.connect(reversed_slot)  # ty: ignore[invalid-argument-type]
        source.changed.connect(other)  # ty: ignore[invalid-argument-type]
        other.connect(relay.record)  # ty: ignore[invalid-argument-type]
        other.disconnect(relay.record)  # ty: ignore[invalid-argument-type]
        relay.record(1, "ready")  # ty: ignore[invalid-argument-type]

    def _check_application_signals(runtime: TaskRuntime, updater: GuiUpdateController, detail: LocalizedText) -> None:
        updater.error_occurred.emit(detail)
        updater.installed_notes_failed.emit("1.0.0", detail)
        updater.error_occurred.emit("offline")  # ty: ignore[invalid-argument-type]
        updater.installed_notes_failed.emit("1.0.0", "offline")  # ty: ignore[invalid-argument-type]
        runtime.state_changed.emit(runtime.state)
        runtime.state_changed.emit("idle")  # ty: ignore[invalid-argument-type]
        runtime._finished.emit("running")  # ty: ignore[invalid-argument-type]
        updater._bytes_received.emit(("full", 10, "bad"))  # ty: ignore[invalid-argument-type]

    def _check_progress_signals(
        runtime: TaskRuntime,
        editor: ConfigEditorWidget,
        window: MainWindow,
        page: PaintStatusPage,
        snapshot: PaintSnapshot,
    ) -> None:
        assert_type(runtime.progress_changed, BoundSignal[int, PaintSnapshot])
        runtime.progress_changed.emit(2, snapshot)
        runtime.progress_changed.emit(2, snapshot.identifier)  # ty: ignore[invalid-argument-type]
        runtime.progress_changed.emit(2)  # ty: ignore[missing-argument]
        assert_type(editor.accounts_changed, BoundSignal[tuple[SavedAccount, ...], bool])
        editor.accounts_changed.emit((), True)
        editor.accounts_changed.emit((snapshot,), False)  # ty: ignore[invalid-argument-type]
        window.status_created.emit(page)
        window.status_created.emit(window)  # ty: ignore[invalid-argument-type]

    def _check_metadata_signal(probe: Metadata[bool]) -> None:
        assert_type(probe.completed, BoundSignal[bool | Exception])
        probe.completed.emit(("notes", "url"))  # ty: ignore[invalid-argument-type]


def test_queued_forward_reference_preserves_enum_and_receiver_thread() -> None:
    app = QApplication.instance() or QApplication([])
    source = _Source()
    relay = _Relay()
    assert_type(source.changed, BoundSignal[int, _State])
    assert relay.metaObject().indexOfSlot("record(PyObject,PyObject)") >= 0
    assert relay.metaObject().indexOfSlot("clear()") >= 0
    source.changed.connect(relay.changed, Qt.ConnectionType.QueuedConnection)
    relay.changed.connect(relay.record)

    generation = 2**40 + 7
    worker = Thread(target=source.changed.emit, args=(generation, _State.READY))
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert not relay.events
    app.processEvents()
    [(number, state, thread)] = relay.events
    assert number == generation
    assert state is _State.READY
    assert thread == get_ident()


def test_runtime_progress_keeps_its_original_generation_across_restarts(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.gui.runtime import TaskRuntime
    from app.wplace.progress import PaintPhase, PaintSnapshot, ProgressCallback

    app = QApplication.instance() or QApplication([])
    callbacks: list[ProgressCallback] = []
    observed: list[tuple[int, PaintSnapshot]] = []
    queued = PaintSnapshot(identifier="alpha", minimum=25, phase=PaintPhase.QUEUED)

    async def paint(_failure: object, *, on_progress: ProgressCallback) -> bool:
        callbacks.append(on_progress)
        on_progress(queued)
        return True

    monkeypatch.setattr("app.gui.runtime.run_painter", paint)
    runtime = TaskRuntime()
    runtime.progress_changed.connect(lambda generation, snapshot: observed.append((generation, snapshot)))
    for _ in range(2):
        assert runtime.start()
        runtime.join(timeout=5)
        app.processEvents()
        assert not runtime.is_running
    callbacks[0](queued)
    app.processEvents()
    assert [generation for generation, _ in observed] == [
        runtime.generation - 1,
        runtime.generation,
        runtime.generation - 1,
    ]
    assert all(snapshot is queued for _, snapshot in observed)


def test_callable_payload_and_targeted_disconnect() -> None:
    source = _Source()
    assert source.metaObject().indexOfSignal("format_requested(PyObject,PyObject,PyObject)") >= 0
    labels: list[str] = []

    def render(label: str, enabled: bool, formatter: Callable[[str], str]) -> None:
        labels.append(formatter(label) if enabled else label)

    source.format_requested.connect(render)
    source.format_requested.emit("ready", True, str.upper)
    assert source.format_requested.disconnect(render)
    source.format_requested.emit("hidden", True, str.upper)
    assert labels == ["READY"]


def test_equivalent_string_signals_forward_the_original_object() -> None:
    type Label = str

    class Source(QObject):
        direct = TypedSignal[str]()
        quoted = TypedSignal["str"]()
        alias = TypedSignal[Label]()

    source = Source()
    received: list[str] = []
    source.direct.connect(source.quoted)
    source.quoted.connect(source.alias)
    source.alias.connect(received.append)
    source.direct.emit(_State.READY)
    [value] = received
    assert value is _State.READY


def test_slot_rejects_non_positional_signatures() -> None:
    def variadic(_self: QObject, *_values: int) -> None: ...
    def keyword_only(_self: QObject, *, _value: int) -> None: ...

    for method in (variadic, keyword_only):
        with pytest.raises(TypeError, match="fixed positional parameters"):
            slot(method)
