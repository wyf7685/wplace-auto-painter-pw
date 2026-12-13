"""Atomic JSON persistence and one-time split of the legacy document."""

from typing import Any
lazy import contextlib
lazy import json
lazy import os
lazy import tempfile
lazy from pathlib import Path

lazy from app.const import GLOBAL_CONFIG_FILE, GLOBAL_SCHEMA_FILE, USERS_CONFIG_FILE, USERS_SCHEMA_FILE
lazy from app.utils.func import SecretStrEncoder


def read_document(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise TypeError("Configuration root must be an object")
    return document


def write_document(target: Path, document: dict[str, Any]) -> None:
    contents = json.dumps(document, indent=2, ensure_ascii=False, cls=SecretStrEncoder)
    fd = -1
    temporary: Path | None = None
    try:
        fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        temporary = Path(name)
        stream = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
        temporary = None
    finally:
        if fd >= 0:
            os.close(fd)
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()


# TODO(v0.4.0): Remove the legacy config.json split after the v0.3.x compatibility window.
def migrate_legacy_config() -> None:
    legacy = GLOBAL_CONFIG_FILE.with_name("config.json")
    if not legacy.exists():
        return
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
