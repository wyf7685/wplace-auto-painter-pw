"""Use Python types for static checks and PyObject for all Qt payloads.

Use ``TypedSignal[int, "Snapshot"]()`` for a lazily imported payload. Subscription
is an expression, so an unquoted name would resolve the import at class creation.
"""

from collections.abc import Callable
from types import FunctionType
from typing import TYPE_CHECKING, Protocol
lazy from inspect import CO_VARARGS, CO_VARKEYWORDS

from PySide6.QtCore import QMetaObject, Qt, Signal, Slot

if TYPE_CHECKING:
    from typing import overload

    from PySide6.QtCore import QObject

__all__ = ["BoundSignal", "TypedSignal", "slot"]


class BoundSignal[*Ts](Protocol):
    """The typed view of a native SignalInstance on a QObject."""

    def emit(self, /, *args: *Ts) -> None: ...

    def connect(
        self,
        slot: Callable[[*Ts], object] | BoundSignal[*Ts],
        /,
        type: Qt.ConnectionType = ...,  # noqa: A002
    ) -> QMetaObject.Connection: ...

    def disconnect(self, slot: Callable[[*Ts], object] | BoundSignal[*Ts] | None = None, /) -> bool: ...


class _TypedSignalImpl:
    def __class_getitem__(cls, params: object) -> Callable[[], Signal]:
        count = len(params) if isinstance(params, tuple) else 1
        types = (object,) * count
        return lambda: Signal(*types)


if TYPE_CHECKING:

    class TypedSignal[*Ts]:
        @overload
        def __get__(self, instance: None, owner: type, /) -> Signal: ...
        @overload
        def __get__(self, instance: QObject, owner: type, /) -> BoundSignal[*Ts]: ...

else:
    TypedSignal = _TypedSignalImpl


def slot[F: Callable[..., None]](method: F, /) -> F:
    """Register a fixed-arity instance method without resolving its annotations."""
    if not isinstance(method, FunctionType):
        raise TypeError("@slot requires a Python instance method")
    code = method.__code__
    if not code.co_argcount or code.co_kwonlyargcount or code.co_flags & (CO_VARARGS | CO_VARKEYWORDS):
        raise TypeError(f"{method.__qualname__}: @slot requires self and fixed positional parameters")
    return Slot(*((object,) * (code.co_argcount - 1)))(method)
