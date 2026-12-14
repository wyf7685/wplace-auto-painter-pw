import functools
import re
import sys
import threading
from contextlib import contextmanager, suppress
from typing import Any
lazy import shutil
lazy from collections.abc import Generator
lazy from datetime import UTC, date, datetime, timedelta
lazy from pathlib import Path
lazy from tempfile import NamedTemporaryFile
lazy from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

import loguru

from app.const import LOGS_DIR
lazy from app.config import GlobalConfig

logger: loguru.Logger = loguru.logger
ARCHIVE_DELAY_DAYS, _requested = 3, None
_TAG_RE = re.compile(r"(\\*)(</?(?:[fb]g\s)?[^<>\s]*>)")
log_format = "<g>{time:HH:mm:ss}</g> [<lvl>{level}</lvl>] <c><u>{name}</u></c> | {message}"
_PREFIX_TPL = re.sub(r"\{time:[^}]*\}", "00:00:00", re.sub(r"</?[^<>\s]*>", "", log_format)).split("{message}")[0]


def escape_tag(s: str) -> str:
    return _TAG_RE.sub(r"\1\1\\\2", s)


def log_prefix_width(record_name: str, level: str, logger_name: str = "") -> int:
    return len(_PREFIX_TPL.format(level=level, name=record_name)) + (len(logger_name) + 3 if logger_name else 0)


@functools.cache
def get_log_level() -> int:
    return logger.level(GlobalConfig.load().log_level).no


def _flt(record: loguru.Record) -> bool:
    with suppress(Exception):
        return record["level"].no >= get_log_level()
    return True


def archive_logs(logs_dir: Path, today: date) -> None:
    def no_link(p: Path) -> None:
        if p.is_symlink() or p.is_junction():
            raise OSError(f"Refusing linked log archive path: {p}")

    def verify(zp: Path, expected: set[str], srcs: list[Path]) -> None:
        with ZipFile(zp) as zf:
            if len(names := zf.namelist()) != len(expected) or set(names) != expected:
                raise BadZipFile(f"Unexpected members in {zp}")
            for s in srcs:
                with zf.open(s.name) as m, s.open("rb") as orig:
                    while (c := m.read(1 << 20)) and orig.read(len(c)) == c:
                        pass
                    if c or orig.read(1):
                        raise ValueError(f"Archive content differs from {s}")
            for name in expected.difference(s.name for s in srcs):
                with zf.open(name) as m:
                    while m.read(1 << 20):
                        pass

    cutoff, groups = (today - timedelta(days=ARCHIVE_DELAY_DAYS)).replace(day=1), dict[str, list[Path]]()
    for p in logs_dir.glob("????-??-??.log", case_sensitive=True):
        with suppress(ValueError):
            day = date.fromisoformat(p.stem)
            if day < cutoff and p.stem == day.isoformat() and p.is_file(follow_symlinks=False):
                groups.setdefault(p.name[:7], []).append(p)
    for month, srcs in sorted(groups.items()):
        try:
            target, ordered, existing = logs_dir / "archive" / f"{month}.zip", sorted(srcs), set[str]()
            no_link(logs_dir)
            target.parent.mkdir(exist_ok=True)
            no_link(target.parent)
            no_link(target)
            if target.exists():
                with ZipFile(target) as zf:
                    existing = set(zf.namelist())
            if adds := [s for s in ordered if s.name not in existing]:
                with NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as h:
                    tmp = Path(h.name)
                try:
                    if existing:
                        shutil.copyfile(target, tmp)
                    with ZipFile(tmp, "a" if existing else "w", compression=ZIP_DEFLATED) as zf:
                        for s in adds:
                            zf.write(s, s.name)
                    verify(tmp, existing.union(s.name for s in adds), ordered)
                    no_link(target)
                    tmp.replace(target)
                finally:
                    tmp.unlink(missing_ok=True)
            else:
                verify(target, existing, ordered)
            for src in ordered:
                try:
                    src.unlink()
                except OSError:
                    logger.exception("Failed to remove archived log {}", src)
        except Exception:
            logger.exception("Failed to archive logs for {}", month)


def on_log_rotation(_files: list[str]) -> None:
    if (ev := _requested) is not None:
        ev.set()


@contextmanager
def log_archiving() -> Generator[None]:
    global _requested
    req, stop = threading.Event(), threading.Event()

    def run() -> None:
        while not stop.is_set():
            req.clear()
            try:
                archive_logs(LOGS_DIR, datetime.now(UTC).astimezone().date())
            except Exception:
                logger.exception("Failed to scan daily logs")
            if not stop.is_set():
                req.wait()

    t, _requested = threading.Thread(target=run, name="log-archive"), req
    t.start()
    try:
        yield
    finally:
        _requested = None
        stop.set()
        req.set()
        t.join()


LOGS_DIR.mkdir(parents=True, exist_ok=True)
logger.remove()
_kw: dict[str, Any] = {"level": "DEBUG", "diagnose": False, "enqueue": True, "format": log_format}
if sys.stdout:
    logger.add(sys.stdout, filter=_flt, **_kw)
logger.add(LOGS_DIR / "{time:YYYY-MM-DD}.log", rotation="00:00", retention=on_log_rotation, encoding="utf-8", **_kw)
