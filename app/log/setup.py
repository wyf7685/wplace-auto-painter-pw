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


log_format = "<g>{time:HH:mm:ss}</g> [<lvl>{level}</lvl>] <c><u>{name}</u></c> | {message}"

# Everything `log_format` renders before `{message}`, with loguru's color tags
# stripped (loguru removes them before the text reaches the terminal). The
# `{time:...}` spec is loguru's own, not `str.format`'s, so it is replaced by a
# sample rendering of the same width rather than being formatted.
_LOG_PREFIX_TEMPLATE = re.sub(
    r"\{time:[^}]*\}",
    "00:00:00",
    re.sub(r"</?[^<>\s]*>", "", log_format),
).split("{message}")[0]


def log_prefix_width(record_name: str, level: str, logger_name: str = "") -> int:
    """Terminal columns consumed by the log prefix, used to size ANSI previews."""
    prefix = _LOG_PREFIX_TEMPLATE.format(level=level, name=record_name)
    # `LoggerWrapper` prepends "<logger_name> | " to the message body.
    return len(prefix) + (len(logger_name) + len(" | ") if logger_name else 0)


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
