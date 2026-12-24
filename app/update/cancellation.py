from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar

_checks: ContextVar[tuple[Callable[[], bool], ...]] = ContextVar("update_cancellation", default=())


class UpdateCancelled(BaseException):
    """Stop an update without reporting a failure."""


@contextmanager
def cancellation_scope(cancelled: Callable[[], bool]) -> Generator[None]:
    """Keep outer cancellation requests visible to nested operations."""
    with _checks.set((*_checks.get(), cancelled)):
        yield


def checkpoint() -> None:
    for cancelled in _checks.get():
        if cancelled():
            raise UpdateCancelled
