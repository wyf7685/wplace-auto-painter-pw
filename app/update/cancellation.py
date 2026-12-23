from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar

_checks: ContextVar[tuple[Callable[[], bool], ...]] = ContextVar("update_cancellation", default=())


class UpdateCancelled(BaseException):
    """Stop an update without triggering error reporting or full download fallback."""


@contextmanager
def cancellation_scope(cancelled: Callable[[], bool]) -> Generator[None]:
    """Keep outer cancellation requests visible to nested operations."""
    with _checks.set((*_checks.get(), cancelled)):
        yield


def checkpoint() -> None:
    for cancelled in _checks.get():
        if cancelled():
            raise UpdateCancelled
