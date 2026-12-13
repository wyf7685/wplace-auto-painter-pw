import functools
import logging
import re
import sys
lazy import inspect
lazy from collections.abc import Callable

import loguru

from app.const import LOGS_DIR
from app.log_archive import on_log_rotation
lazy from app.config import GlobalConfig

logger: loguru.Logger = loguru.logger


def escape_tag(s: str) -> str:
    """用于记录带颜色日志时转义 `<tag>` 类型特殊标签

    参考: [loguru color 标签](https://loguru.readthedocs.io/en/stable/api/logger.html#color)

    参数:
        s: 需要转义的字符串
    """
    return re.sub(r"</?((?:[fb]g\s)?[^<>\s]*)>", r"\\\g<0>", s)


# https://loguru.readthedocs.io/en/stable/overview.html#entirely-compatible-with-standard-logging
class LoguruHandler(logging.Handler):  # pragma: no cover
    """logging 与 loguru 之间的桥梁，将 logging 的日志转发到 loguru。"""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno

        frame, depth = inspect.currentframe(), 0
        while frame and (depth == 0 or frame.f_code.co_filename == logging.__file__):
            frame = frame.f_back
            depth += 1

        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


log_format = "<g>{time:HH:mm:ss}</g> [<lvl>{level}</lvl>] <c><u>{name}</u></c> | {message}"

# Everything `log_format` renders before `{message}`, with loguru's color tags
# stripped (loguru removes them before the text reaches the terminal). The
# `{time:...}` spec is loguru's own, not `str.format`'s, so it is replaced by a
# sample rendering of the same width rather than being formatted.
_LOG_PREFIX_TEMPLATE = re.sub(r"\{time:[^}]*\}", "00:00:00", re.sub(r"</?[^<>\s]*>", "", log_format)).split(
    "{message}"
)[0]


def log_prefix_width(record_name: str, level: str, logger_name: str = "") -> int:
    """Terminal columns consumed by the log prefix, used to size ANSI previews."""
    prefix = _LOG_PREFIX_TEMPLATE.format(level=level, name=record_name)
    # `LoggerWrapper` prepends "<logger_name> | " to the message body.
    return len(prefix) + (len(logger_name) + len(" | ") if logger_name else 0)


LOGS_DIR.mkdir(parents=True, exist_ok=True)
logger.remove()


@functools.cache
def get_log_level() -> int:
    return logger.level(GlobalConfig.load().log_level).no


def log_level_filter() -> Callable[[loguru.Record], bool]:
    def filter_func(record: loguru.Record) -> bool:
        try:
            return record["level"].no >= get_log_level()
        except Exception:
            return True

    return filter_func


if sys.stdout:
    stdout_id = logger.add(
        sys.stdout,
        level="DEBUG",
        diagnose=False,
        enqueue=True,
        format=log_format,
        filter=log_level_filter(),
    )

file_id = logger.add(
    str(LOGS_DIR / "{time:YYYY-MM-DD}.log"),
    rotation="00:00",
    retention=on_log_rotation,
    level="DEBUG",
    diagnose=False,
    enqueue=True,
    format=log_format,
    encoding="utf-8",
)
