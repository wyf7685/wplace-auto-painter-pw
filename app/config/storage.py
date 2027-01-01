"""Read configuration sections and atomically replace persisted files."""

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any
lazy import tempfile


def read_document(path: Path) -> dict[str, Any]:
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    document = json.loads(content)
    if not isinstance(document, dict):
        raise TypeError("Configuration root must be an object")
    return document


def write_temp_bytes(directory: Path, *, prefix: str, suffix: str, data: bytes, fsync: bool = False) -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=directory)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(data)
            stream.flush()
            if fsync:
                os.fsync(stream.fileno())
    except Exception:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise
    return temporary


def _replace_document(temporary: Path, target: Path) -> None:
    # Windows readers can briefly deny rename even after we close the flushed file.
    for delay in (0.01, 0.02, 0.04, 0.08):
        try:
            temporary.replace(target)
        except PermissionError as exc:
            if getattr(exc, "winerror", None) != 32:  # ERROR_SHARING_VIOLATION
                raise
            time.sleep(delay)
        else:
            return
    temporary.replace(target)


def write_document(target: Path, document: dict[str, Any]) -> None:
    write_atomic_bytes(target, json.dumps(document, indent=2, ensure_ascii=False).encode("utf-8"))


def write_atomic_bytes(target: Path, payload: bytes) -> None:
    temporary = write_temp_bytes(target.parent, prefix=f".{target.name}.", suffix=".tmp", data=payload, fsync=True)
    try:
        _replace_document(temporary, target)
    except Exception:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise
