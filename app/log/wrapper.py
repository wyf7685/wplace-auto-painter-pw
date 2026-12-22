import functools
import inspect
from collections.abc import Callable
from typing import Any, Literal, cast

from .setup import escape_tag, logger


def _copy_params[**P, R](
    source: Callable[P, object],
    target: Callable[..., R],
) -> Callable[P, R]:
    return cast("Callable[P, R]", functools.update_wrapper(target, source))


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

    def _opt_impl(self, **options: Any) -> LoggerWrapper:
        cloned = LoggerWrapper(self.logger_name, _escaped=True)
        cloned._opt = self._opt | {k: v for k, v in options.items() if k in _VALID_OPTION_KEYS}
        return cloned

    opt = _copy_params(logger.opt, _opt_impl)

    def log(
        self,
        level: _ValidLogLevel,
        message: str,
        exception: _ExceptionOpt = None,
        depth: int = 1,
    ) -> None:
        opt: dict[str, Any] = self._opt | {
            "colors": True,
            "exception": self._opt.get("exception") if exception is None else exception,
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
