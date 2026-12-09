"""Back up directory entries without dereferencing their final component.

Backups live beside targets, preserving relative symlink destinations. Recovery
checks backup entries even when a move takes effect before reporting failure.
"""

from dataclasses import dataclass
lazy import os
lazy import tempfile
lazy from collections.abc import Iterable
lazy from contextlib import suppress
lazy from pathlib import Path

lazy from app.log import logger

lazy from .plan import TemplatePlan, image_dimensions


def _write_temp(directory: Path, *, prefix: str, suffix: str, data: bytes) -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=directory)
    temporary = Path(name)
    try:
        stream = os.fdopen(fd, "wb")
        fd = -1
        with stream:
            stream.write(data)
            stream.flush()
    except Exception:
        if fd >= 0:
            os.close(fd)
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise
    else:
        return temporary


def _created_directories(path: Path) -> list[Path]:
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    return missing


def _remove_empty_directories(directories: list[Path]) -> None:
    for directory in directories:
        with suppress(OSError):
            directory.rmdir()


def _discard_temporary(paths: Iterable[Path]) -> None:
    for path in paths:
        with suppress(OSError):
            path.unlink(missing_ok=True)


def _entry_exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


@dataclass(slots=True)
class TemplateChange:
    template: TemplatePlan
    stage: Path
    backup: Path | None = None
    attempted: bool = False
    preserve_backup: bool = False


class TemplateSaveError(Exception):
    def __init__(self, template: TemplatePlan, error: Exception) -> None:
        super().__init__(str(error))
        self.template = template
        self.error = error


class TemplateTransaction:
    """Own template mutations until the configuration commit succeeds."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.changes: list[TemplateChange] = []
        self.created_directories: list[Path] = []

    def stage(self, templates: tuple[TemplatePlan, ...]) -> None:
        if not templates:
            return
        template = templates[0]
        try:
            self.created_directories = _created_directories(self.directory)
            self.directory.mkdir(parents=True, exist_ok=True)
            for template in templates:
                if template.data is None:
                    raise ValueError("Template import has not been validated.")
                stage = _write_temp(self.directory, prefix=f".{template.file_id}.", suffix=".stage", data=template.data)
                self.changes.append(TemplateChange(template, stage))
                dimensions = image_dimensions(stage.read_bytes())
                if dimensions is None or dimensions != template.dimensions:
                    raise ValueError("Staged template image verification failed.")
        except Exception as exc:
            raise TemplateSaveError(template, exc) from exc

    def install(self) -> None:
        for change in self.changes:
            template = change.template
            try:
                if _entry_exists(template.target):
                    if template.target.is_dir() and not template.target.is_symlink():
                        raise IsADirectoryError(f"Template target is a directory: {template.target}")
                    change.backup = _write_temp(
                        self.directory, prefix=f".{template.file_id}.", suffix=".backup", data=b""
                    )
                    change.backup.unlink()
                    # Record before moving: the move can succeed and then raise.
                    change.attempted = True
                    template.target.replace(change.backup)
                # Replacement can take effect before reporting failure.
                change.attempted = True
                change.stage.replace(template.target)
            except Exception as exc:
                raise TemplateSaveError(template, exc) from exc

    def rollback(self) -> list[str]:
        errors: list[str] = []
        for change in reversed(self.changes):
            if not change.attempted:
                continue
            target, backup = change.template.target, change.backup
            try:
                if backup is not None and _entry_exists(backup):
                    backup.replace(target)
                    change.backup = None
                elif not change.stage.exists():
                    target.unlink(missing_ok=True)
            except Exception as exc:
                backup_detail = f" (backup: {backup})" if backup is not None else ""
                errors.append(f"{target.name}{backup_detail}: {exc}")
                if isinstance(exc, OSError):
                    logger.opt(exception=exc).error(
                        "Configuration save rollback failed; user_key={!r}, target={!s}, backup={!s}",
                        change.template.import_user_key,
                        target,
                        backup,
                    )
                change.preserve_backup = backup is not None
        self.cleanup()
        _remove_empty_directories(self.created_directories)
        return errors

    def cleanup(self) -> None:
        _discard_temporary(change.stage for change in self.changes)
        _discard_temporary(
            change.backup for change in self.changes if change.backup is not None and not change.preserve_backup
        )
