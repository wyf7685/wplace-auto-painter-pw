import functools
import inspect
import threading
from collections.abc import Callable, Coroutine
from typing import Any, cast

lazy import anyio

from app.log import escape_tag, logger
lazy from app.proxy import redact_url_credentials

type AsyncCallable[**P, R] = Callable[P, Coroutine[None, None, R]]


def with_retry[**P, R](
    *exceptions: type[Exception],
    retries: int = 3,
    delay: float = 0,
) -> Callable[[AsyncCallable[P, R]], AsyncCallable[P, R]]:
    if retries < 1 or delay < 0:
        raise ValueError("retries must be >= 1 and delay must be >= 0")
    exc_types: tuple[type[Exception], ...] = exceptions or (Exception,)

    def decorator(func: AsyncCallable[P, R]) -> AsyncCallable[P, R]:
        func_name = escape_tag(getattr(func, "__name__", repr(func)))

        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            caught: list[Exception] = []
            for attempt in range(1, retries + 1):
                try:
                    return await func(*args, **kwargs)
                except exc_types as exc:
                    detail = escape_tag(redact_url_credentials(repr(exc)))
                    logger.opt(colors=True).debug(
                        f"Call <g>{func_name}</> attempt <y>{attempt}</>/<y>{retries}</> failed: <r>{detail}</>"
                    )
                    caught.append(exc)
                    await anyio.sleep(delay)
            raise ExceptionGroup(f"All {retries} attempts failed", caught) from caught[0]

        return wrapper

    return decorator


def with_semaphore[T: Callable](initial_value: int) -> Callable[[T], T]:
    def decorator(func: T) -> T:
        if inspect.iscoroutinefunction(func):
            async_sem = anyio.Semaphore(initial_value)
            afunc = cast("AsyncCallable[[T], T]", func)

            @functools.wraps(func)
            async def wrapper_async(*args: Any, **kwargs: Any) -> Any:
                async with async_sem:
                    return await afunc(*args, **kwargs)

            wrapper = wrapper_async
        else:
            sync_sem = threading.Semaphore(initial_value)

            @functools.wraps(func)
            def wrapper_sync(*args: Any, **kwargs: Any) -> Any:
                with sync_sem:
                    return func(*args, **kwargs)

            wrapper = wrapper_sync

        return cast("T", wrapper)

    return decorator
