import functools
import inspect
import time
import types
from collections.abc import Callable, Coroutine
from typing import Self, cast

from .setup import escape_tag, logger


class PerfLog:
    def __init__(self, on_start: str, on_end: str) -> None:
        self._on_start = on_start
        self._on_end = on_end
        self._start: float | None = None
        self._end: float | None = None

    def __enter__(self) -> Self:
        self._start = time.perf_counter()
        logger.opt(colors=True).debug(self._on_start.format(start=self._start))
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_traceback: types.TracebackType | None,
    ) -> None:
        self._end = time.perf_counter()
        logger.opt(colors=True).debug(self._on_end.format(end=self._end, elapsed=self.elapsed))

    async def __aenter__(self) -> Self:
        return self.__enter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_traceback: types.TracebackType | None,
    ) -> None:
        self.__exit__(exc_type, exc_value, exc_traceback)

    @property
    def start(self) -> float:
        if self._start is None:
            raise ValueError("Start time not set yet")
        return self._start

    @property
    def end(self) -> float:
        if self._end is None:
            raise ValueError("End time not set yet")
        return self._end

    @property
    def elapsed(self) -> float:
        return self.end - self.start

    @classmethod
    def for_action(cls, action: str) -> Self:
        return cls(
            f"Starting <i><c>{action}</></> at <c>{{start:.2f}}</>",
            f"Finished <i><c>{action}</></> at <c>{{end:.2f}}</>, elapsed <c>{{elapsed:.2f}}</>s",
        )

    @classmethod
    def for_method[**P, R](cls, method_name: str | None = None) -> Callable[[Callable[P, R]], Callable[P, R]]:
        def decorator(func: Callable[P, R]) -> Callable[P, R]:
            name = method_name or escape_tag(getattr(func, "__name__", repr(func)))

            if inspect.iscoroutinefunction(func):
                afunc = cast("Callable[P, Coroutine[None, None, R]]", func)

                async def wrapper_async(*args: P.args, **kwargs: P.kwargs) -> R:
                    with cls.for_action(f"<y>method</> {name}"):
                        return await afunc(*args, **kwargs)

                wrapper = wrapper_async
            else:

                def wrapper_sync(*args: P.args, **kwargs: P.kwargs) -> R:
                    with cls.for_action(f"<y>method</> {name}"):
                        return func(*args, **kwargs)

                wrapper = wrapper_sync

            return cast("Callable[P, R]", functools.update_wrapper(wrapper, func))

        return decorator
