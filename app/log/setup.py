import functools
import re
import sys
from collections.abc import Callable
from pathlib import Path

import loguru

lazy from app.config import GlobalConfig

lazy from .archive import on_log_rotation

logger: loguru.Logger = loguru.logger

_TAG_RE = re.compile(r"(\\*)(</?(?:[fb]g\s)?[^<>\s]*>)")


def escape_tag(s: str) -> str:
    """Escape `<tag>` markup for colorized Loguru messages, preserving preceding backslashes."""
    return _TAG_RE.sub(r"\1\1\\\2", s)


_LOG_PREFIX = "<g>{time:HH:mm:ss}</g> [<lvl>{level}</lvl>] <c><u>{name}</u></c> | "
_LOG_FORMAT = _LOG_PREFIX + "{message}\n{exception}"
_USER_LOG_FORMAT = _LOG_PREFIX + "<lm>{extra[user_id]}</lm> | {message}\n{exception}"

# Strip markup and substitute a fixed-width time for ANSI preview sizing.
_LOG_PREFIX_TEMPLATE = re.sub(r"\{time:[^}]*\}", "00:00:00", re.sub(r"</?[^<>\s]*>", "", _LOG_PREFIX))


def user_logger(identifier: str) -> loguru.Logger:
    return logger.bind(user_id=identifier).opt(colors=True)


def log_format(record: loguru.Record) -> str:
    return _USER_LOG_FORMAT if "user_id" in record["extra"] else _LOG_FORMAT


def log_prefix_width(record_name: str, level: str, user_id: str = "") -> int:
    """Terminal columns consumed by the log prefix, used to size ANSI previews."""
    prefix = _LOG_PREFIX_TEMPLATE.format(level=level, name=record_name)
    return len(prefix) + (len(user_id) + len(" | ") if user_id else 0)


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


def setup_logging(logs_dir: Path) -> None:
    """Replace process sinks once at startup, before attaching any GUI sinks."""
    logger.remove()
    if sys.stdout:
        logger.add(
            sys.stdout,
            level="DEBUG",
            diagnose=False,
            enqueue=True,
            format=log_format,
            filter=log_level_filter(),
        )

    logger.add(
        str(logs_dir / "{time:YYYY-MM-DD}.log"),
        rotation="00:00",
        retention=on_log_rotation,
        level="DEBUG",
        diagnose=False,
        enqueue=True,
        format=log_format,
        encoding="utf-8",
    )
