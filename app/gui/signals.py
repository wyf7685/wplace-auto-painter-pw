"""Type Qt signal connections without wrapping the bound signal or its receivers.

Use ``TypedSignal[int, "Snapshot"]()`` for a lazily imported payload. Subscription
is an expression, so an unquoted name would resolve the import at class creation.
"""

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, cast

from PySide6.QtCore import QMetaObject, Qt, Signal

if TYPE_CHECKING:
    from typing import overload

    from PySide6.QtCore import QObject

__all__ = ["BoundSignal", "TypedSignal"]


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
        if not isinstance(params, tuple):
            params = (params,)
        # Subclasses such as StrEnum must retain their Python identity in transit.
        types = tuple(cast("type", t) if t in (bool, int, float, str) else object for t in params)
        return lambda: Signal(*types)


if TYPE_CHECKING:

    class TypedSignal[*Ts]:
        @overload
        def __get__(self, instance: None, owner: type, /) -> Signal: ...
        @overload
        def __get__(self, instance: QObject, owner: type, /) -> BoundSignal[*Ts]: ...
        def __get__(self, instance: QObject | None, owner: type, /) -> Signal | BoundSignal[*Ts]: ...

else:
    TypedSignal = _TypedSignalImpl
