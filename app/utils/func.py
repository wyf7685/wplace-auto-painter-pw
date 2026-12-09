import inspect
from json import JSONEncoder
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Self, TypedDict, cast, overload
lazy import base64
lazy import datetime as dt
lazy import functools
lazy import subprocess
lazy import sys
lazy import threading
lazy import time
lazy import types
lazy from collections.abc import Callable, Coroutine, Generator

from pydantic import BaseModel, Field, SecretStr, field_validator
lazy import anyio

from app.log import escape_tag, logger

type AsyncCallable[**P, R] = Callable[P, Coroutine[None, None, R]]


def copy_params[**P, R](
    source: Callable[P, object],
    target: Callable[..., R],
) -> Callable[P, R]:
    return cast("Callable[P, R]", functools.update_wrapper(target, source))


class _SubprocessOptions(TypedDict):
    startupinfo: NotRequired[subprocess.STARTUPINFO]
    creationflags: NotRequired[int]


def subprocess_options() -> _SubprocessOptions:
    if sys.platform != "win32":
        return {}

    # 在 Windows 下使用 pyinstaller console=False 打包时
    # 隐藏启动 subprocess 的控制台窗口
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    creationflags = subprocess.CREATE_NO_WINDOW
    return {"startupinfo": startupinfo, "creationflags": creationflags}


def with_retry[**P, R](
    *exc: type[Exception],
    retries: int = 3,
    delay: float = 0,
) -> Callable[[AsyncCallable[P, R]], AsyncCallable[P, R]]:
    assert retries >= 1, "retries must be at least 1"
    assert delay >= 0, "delay must be non-negative"

    if not exc:
        exc_types = Exception
    elif len(exc) == 1:
        exc_types = exc[0]
    else:
        exc_types = (*exc,)

    def decorator(func: AsyncCallable[P, R]) -> AsyncCallable[P, R]:
        func_name = escape_tag(getattr(func, "__name__", repr(func)))

        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            caught: list[Exception] = []

            for attempt in range(retries):
                try:
                    return await func(*args, **kwargs)
                except exc_types as e:
                    logger.opt(colors=True).debug(
                        f"函数 <g>{func_name}</> "
                        f"第 <y>{attempt + 1}</>/<y>{retries}</> 次调用失败: "
                        f"<r>{escape_tag(repr(e))}</>"
                    )
                    caught.append(e)
                    await anyio.sleep(delay)

            raise ExceptionGroup(f"所有 {retries} 次尝试均失败", caught) from caught[0]

        return wrapper

    return decorator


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
        return self.__exit__(exc_type, exc_value, exc_traceback)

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
                afunc = cast("AsyncCallable[P, R]", func)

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


class _TokenPayload(BaseModel):
    user_id: int = Field(alias="userId")
    session_id: str = Field(alias="sessionId")
    iss: str
    exp: int
    iat: int

    @field_validator("exp", "iat")
    @classmethod
    def validate_timestamp(cls, value: int) -> int:
        try:
            dt.datetime.fromtimestamp(value, dt.UTC)
        except (OverflowError, OSError, ValueError) as error:
            raise ValueError("timestamp must be representable as a UTC datetime") from error
        return value

    @property
    def expires_at(self) -> dt.datetime:
        return dt.datetime.fromtimestamp(self.exp, dt.UTC)


def is_token_expired(token: str, ahead_secs: int = 60) -> bool:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return True

        payload = parts[1]
        if rem := len(payload) % 4:
            payload += "=" * (4 - rem)

        payload = _TokenPayload.model_validate_json(base64.urlsafe_b64decode(payload).decode())
        return (payload.expires_at - dt.datetime.now(dt.UTC)).total_seconds() < ahead_secs
    except Exception:
        return True


class SecretStrEncoder(JSONEncoder):
    def default(self, o: Any) -> Any:
        if isinstance(o, SecretStr):
            return o.get_secret_value()
        return super().default(o)


type _ValidLogLevel = Literal["TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"]
type _ExceptionOpt = BaseException | bool | None
_valid_log_levels: set[_ValidLogLevel] = {
    "TRACE",
    "DEBUG",
    "INFO",
    "SUCCESS",
    "WARNING",
    "ERROR",
    "CRITICAL",
}
_valid_option_keys: set[str] = {param for param in inspect.signature(logger.opt).parameters if param != "self"}


class LoggerWrapper:
    def __init__(self, logger_name: str) -> None:
        self.logger_name = escape_tag(logger_name)
        self.logger = logger
        self._opt: dict[str, Any] = {}

    def _opt_impl(self, **options: Any) -> LoggerWrapper:
        opt = self._opt | {k: v for k, v in options.items() if k in _valid_option_keys}
        new_wrapper = LoggerWrapper(self.logger_name)
        new_wrapper._opt = opt
        return new_wrapper

    opt = copy_params(logger.opt, _opt_impl)

    def log(
        self,
        level: _ValidLogLevel,
        message: str,
        exception: _ExceptionOpt = None,
        depth: int = 1,
    ) -> None:
        opt: dict[str, Any] = self._opt | {
            "colors": True,
            "exception": exception,
            "depth": self._opt.get("depth", 0) + depth,
        }
        self.logger.opt(**opt).log(level, f"<lm>{self.logger_name}</lm> | {message}")

    def exception(self, message: str, /) -> None:
        self.log("ERROR", message, exception=True, depth=2)

    __call__ = log

    if TYPE_CHECKING:

        def trace(self, message: str, /, exception: _ExceptionOpt = None) -> None: ...
        def debug(self, message: str, /, exception: _ExceptionOpt = None) -> None: ...
        def info(self, message: str, /, exception: _ExceptionOpt = None) -> None: ...
        def success(self, message: str, /, exception: _ExceptionOpt = None) -> None: ...
        def warning(self, message: str, /, exception: _ExceptionOpt = None) -> None: ...
        def error(self, message: str, /, exception: _ExceptionOpt = None) -> None: ...
        def critical(self, message: str, /, exception: _ExceptionOpt = None) -> None: ...
    else:

        def __getattr__(self, item: str) -> Callable[[str, _ExceptionOpt], None]:
            level = item.upper()
            if level not in _valid_log_levels:
                raise AttributeError(f"Invalid log level: {item}")

            def method(message: str, exception: _ExceptionOpt = None) -> None:
                self.log(level, message, exception=exception, depth=2)

            setattr(self, item, method)
            return method


def logger_wrapper(logger_name: str, /) -> LoggerWrapper:
    return LoggerWrapper(logger_name)


@overload
def flatten_exception_group[T: BaseException](exc: BaseExceptionGroup[T]) -> Generator[T]: ...
@overload
def flatten_exception_group[T: BaseException](exc: BaseExceptionGroup[T] | T) -> Generator[T]: ...


def flatten_exception_group[T: BaseException](
    exc: BaseExceptionGroup[T] | T,
) -> Generator[T]:
    if not isinstance(exc, BaseExceptionGroup):
        yield exc
        return

    if TYPE_CHECKING:
        exc = cast("BaseExceptionGroup[T]", exc)
    for child in exc.exceptions:
        yield from flatten_exception_group(child)
