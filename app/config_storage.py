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


def write_document(target: Path, document: dict[str, Any], *, create_only: bool = False) -> None:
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
        if create_only:
            if os.name == "nt":
                temporary.rename(target)
            else:
                os.link(temporary, target)
        else:
            temporary.replace(target)
            temporary = None
    finally:
        if fd >= 0:
            os.close(fd)
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()


def migrate_legacy_config() -> None:
    directory = GLOBAL_CONFIG_FILE.parent
    legacy = directory / "config.json"
    marker = directory / ".config.split.json"
    if not legacy.exists():
        return
    try:
        state = read_document(marker)
    except FileNotFoundError:
        # Never repopulate an intentionally removed section from an old backup.
        if GLOBAL_CONFIG_FILE.exists() or USERS_CONFIG_FILE.exists():
            write_document(marker, {"complete": True})
            return
    else:
        if state["complete"]:
            return

    document = read_document(legacy)
    users = document.pop("users", [])
    document["$schema"] = GLOBAL_SCHEMA_FILE.name
    write_document(marker, {"complete": False})
    for path, section in (
        (GLOBAL_CONFIG_FILE, document),
        (USERS_CONFIG_FILE, {"$schema": USERS_SCHEMA_FILE.name, "users": users}),
    ):
        try:
            write_document(path, section, create_only=True)
        except FileExistsError:
            # A previous attempt already published this file.
            read_document(path)
    write_document(marker, {"complete": True})
