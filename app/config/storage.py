"""Atomic JSON persistence and one-time split of the legacy document."""

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any
lazy import tempfile

lazy from app.const import GLOBAL_CONFIG_FILE, GLOBAL_SCHEMA_FILE, USERS_CONFIG_FILE, USERS_SCHEMA_FILE


def read_document(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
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


# TODO(v0.4.0): Remove the legacy config.json split after the v0.3.x compatibility window.
def migrate_legacy_config() -> None:
    legacy = GLOBAL_CONFIG_FILE.with_name("config.json")
    if not legacy.exists():
        return
    if os.name != "nt":
        with contextlib.suppress(OSError):
            legacy.chmod(0o600)
    need_global = not GLOBAL_CONFIG_FILE.exists()
    need_users = not USERS_CONFIG_FILE.exists()
    if not need_global and not need_users:
        return

    # Keep the original for rollback and resume a partial split without overwriting edits.
    document = read_document(legacy)
    users = document.pop("users", [])
    if need_global:
        document["$schema"] = GLOBAL_SCHEMA_FILE.name
        write_document(GLOBAL_CONFIG_FILE, document)
    if need_users:
        write_document(USERS_CONFIG_FILE, {"$schema": USERS_SCHEMA_FILE.name, "users": users})
