import os
from collections.abc import Callable
from enum import StrEnum
from threading import Thread, get_ident
from typing import assert_type

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Qt, Slot
from PySide6.QtWidgets import QApplication

from app.gui.signals import BoundSignal, TypedSignal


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

    @Slot(int, object)
    def record(self, number: int, state: _State) -> None:
        self.events.append((number, state, get_ident()))


def test_queued_forward_reference_preserves_enum_and_receiver_thread() -> None:
    app = QApplication.instance() or QApplication([])
    source = _Source()
    relay = _Relay()
    assert_type(source.changed, BoundSignal[int, _State])
    assert source.metaObject().indexOfSignal("changed(int,PyObject)") >= 0
    assert relay.metaObject().indexOfSignal("changed(int,PyObject)") >= 0
    source.changed.connect(relay.changed, Qt.ConnectionType.QueuedConnection)
    relay.changed.connect(relay.record)

    worker = Thread(target=source.changed.emit, args=(7, _State.READY))
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert not relay.events
    app.processEvents()
    [(number, state, thread)] = relay.events
    assert number == 7
    assert state is _State.READY
    assert thread == get_ident()


def test_callable_payload_and_targeted_disconnect() -> None:
    source = _Source()
    assert source.metaObject().indexOfSignal("format_requested(QString,bool,PyObject)") >= 0
    labels: list[str] = []

    def render(label: str, enabled: bool, formatter: Callable[[str], str]) -> None:
        labels.append(formatter(label) if enabled else label)

    source.format_requested.connect(render)
    source.format_requested.emit("ready", True, str.upper)
    assert source.format_requested.disconnect(render)
    source.format_requested.emit("hidden", True, str.upper)
    assert labels == ["READY"]
