import inspect
import re
from json import JSONEncoder
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Self, TypedDict, cast, overload
lazy import base64
lazy import datetime as dt
lazy import functools
lazy import subprocess
lazy import sys
lazy import time
lazy import types
lazy from collections.abc import Callable, Coroutine, Generator

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
lazy import anyio

from app.log import escape_tag, logger

type AsyncCallable[**P, R] = Callable[P, Coroutine[None, None, R]]

_URL_CREDENTIALS_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@]+@")


def redact_url_credentials(text: str) -> str:
    """Strip embedded `user:pass@` credentials from URLs before logging or displaying errors."""
    return _URL_CREDENTIALS_RE.sub(r"\1***@", text)


class _SubprocessOptions(TypedDict):
    startupinfo: NotRequired[subprocess.STARTUPINFO]
    creationflags: NotRequired[int]


def subprocess_options() -> _SubprocessOptions:
    if sys.platform != "win32":
        return {}

    # Hide spawned console windows when packaged with PyInstaller console=False on Windows.
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": startupinfo, "creationflags": subprocess.CREATE_NO_WINDOW}


def with_retry[**P, R](
    *exc: type[Exception],
    retries: int = 3,
    delay: float = 0,
) -> Callable[[AsyncCallable[P, R]], AsyncCallable[P, R]]:
    if retries < 1 or delay < 0:
        raise ValueError("retries must be >= 1 and delay must be >= 0")
    exc_types: tuple[type[Exception], ...] = exc or (Exception,)

    def decorator(func: AsyncCallable[P, R]) -> AsyncCallable[P, R]:
        func_name = escape_tag(getattr(func, "__name__", repr(func)))

        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            caught: list[Exception] = []
            for attempt in range(1, retries + 1):
                try:
                    return await func(*args, **kwargs)
                except exc_types as err:
                    detail = escape_tag(redact_url_credentials(repr(err)))
                    logger.opt(colors=True).debug(
                        f"Call <g>{func_name}</> attempt <y>{attempt}</>/<y>{retries}</> failed: <r>{detail}</>"
                    )
                    caught.append(err)
                    await anyio.sleep(delay)
            raise ExceptionGroup(f"All {retries} attempts failed", caught) from caught[0]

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
        self.__exit__(exc_type, exc_value, exc_traceback)

    @property
    def elapsed(self) -> float:
        if self._start is None or self._end is None:
            raise ValueError("PerfLog timing is incomplete")
        return self._end - self._start

    @classmethod
    def for_action(cls, action: str) -> Self:
        return cls(
            f"Starting <i><c>{action}</></> at <c>{{start:.2f}}</>",
            f"Finished <i><c>{action}</></> at <c>{{end:.2f}}</>, elapsed <c>{{elapsed:.2f}}</>s",
        )

    @classmethod
    def for_method[**P, R](cls, method_name: str | None = None) -> Callable[[AsyncCallable[P, R]], AsyncCallable[P, R]]:
        def decorator(func: AsyncCallable[P, R]) -> AsyncCallable[P, R]:
            name = method_name or escape_tag(getattr(func, "__name__", repr(func)))

            @functools.wraps(func)
            async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                with cls.for_action(f"<y>method</> {name}"):
                    return await func(*args, **kwargs)

            return wrapper

        return decorator


def with_semaphore[**P, R](initial_value: int) -> Callable[[AsyncCallable[P, R]], AsyncCallable[P, R]]:
    def decorator(func: AsyncCallable[P, R]) -> AsyncCallable[P, R]:
        semaphore = anyio.Semaphore(initial_value)

        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            async with semaphore:
                return await func(*args, **kwargs)

        return wrapper

    return decorator


class _TokenPayload(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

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
        payload_b64 = parts[1]
        if rem := len(payload_b64) % 4:
            payload_b64 += "=" * (4 - rem)
        payload = _TokenPayload.model_validate_json(base64.urlsafe_b64decode(payload_b64).decode())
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
_VALID_OPTION_KEYS: frozenset[str] = frozenset(
    param for param in inspect.signature(logger.opt).parameters if param != "self"
)


class LoggerWrapper:
    def __init__(self, logger_name: str, *, _escaped: bool = False) -> None:
        self.logger_name = logger_name if _escaped else escape_tag(logger_name)
        self.logger = logger
        self._opt: dict[str, Any] = {}

    def opt(self, **options: Any) -> LoggerWrapper:
        cloned = LoggerWrapper(self.logger_name, _escaped=True)
        cloned._opt = self._opt | {k: v for k, v in options.items() if k in _VALID_OPTION_KEYS}
        return cloned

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

    __call__ = log

    def trace(self, message: str, /, exception: _ExceptionOpt = None) -> None:
        self.log("TRACE", message, exception=exception, depth=2)

    def debug(self, message: str, /, exception: _ExceptionOpt = None) -> None:
        self.log("DEBUG", message, exception=exception, depth=2)

    def info(self, message: str, /, exception: _ExceptionOpt = None) -> None:
        self.log("INFO", message, exception=exception, depth=2)

    def success(self, message: str, /, exception: _ExceptionOpt = None) -> None:
        self.log("SUCCESS", message, exception=exception, depth=2)

    def warning(self, message: str, /, exception: _ExceptionOpt = None) -> None:
        self.log("WARNING", message, exception=exception, depth=2)

    def error(self, message: str, /, exception: _ExceptionOpt = None) -> None:
        self.log("ERROR", message, exception=exception, depth=2)

    def critical(self, message: str, /, exception: _ExceptionOpt = None) -> None:
        self.log("CRITICAL", message, exception=exception, depth=2)

    def exception(self, message: str, /) -> None:
        self.log("ERROR", message, exception=True, depth=2)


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
