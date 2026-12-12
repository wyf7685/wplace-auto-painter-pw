"""Publish immutable images without ever overwriting an existing directory entry."""

from contextlib import contextmanager
from dataclasses import dataclass
lazy import os
lazy import tempfile
lazy from collections.abc import Generator
lazy from contextlib import suppress
lazy from pathlib import Path

lazy from bot7685_ext.wplace import template_dimensions

lazy from app.log import logger


def image_dimensions(data: bytes) -> tuple[int, int] | None:
    try:
        width, height = template_dimensions(data)
    except Exception:
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


@dataclass(frozen=True, slots=True)
class TemplatePlan:
    target: Path
    import_user_key: str
    data: bytes

    def matches_target(self, cached: TemplatePlan | None = None) -> bool:
        if not self.target.is_file(follow_symlinks=False):
            return False
        return cached is self if cached is not None else self.target.read_bytes() == self.data


def _config_identity(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.lstat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino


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


@dataclass(slots=True)
class TemplateChange:
    template: TemplatePlan
    stage: Path
    attempted: bool = False


class TemplateSaveError(Exception):
    def __init__(self, template: TemplatePlan, error: Exception) -> None:
        super().__init__(str(error))
        self.template = template
        self.error = error


class TemplateTransaction:
    """Keep stages until commit so rollback can identify links we created."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.changes: list[TemplateChange] = []
        self.created_directories: list[Path] = []
        self.rollback_errors: list[str] = []

    @contextmanager
    def publish(self, templates: tuple[TemplatePlan, ...], config_file: Path) -> Generator[None]:
        original = _config_identity(config_file)
        try:
            self.stage(templates)
            self.install()
            yield
        except Exception:
            # A failed replace may already have committed the configuration.
            try:
                unchanged = (original is None or original[1] != 0) and _config_identity(config_file) == original
            except OSError:
                unchanged = False
            if unchanged:
                self.rollback_errors = self.rollback()
            else:
                self.cleanup()
            raise
        else:
            self.cleanup()

    def stage(self, templates: tuple[TemplatePlan, ...]) -> None:
        if not templates:
            return
        template = templates[0]
        try:
            self.created_directories = _created_directories(self.directory)
            self.directory.mkdir(parents=True, exist_ok=True)
            for template in templates:
                stage = _write_temp(self.directory, prefix=".template.", suffix=".stage", data=template.data)
                self.changes.append(TemplateChange(template, stage))
        except Exception as exc:
            raise TemplateSaveError(template, exc) from exc

    def install(self) -> None:
        for change in self.changes:
            template = change.template
            try:
                # Atomic create-only publication. Another writer may have won since preflight.
                change.attempted = True
                try:
                    os.link(change.stage, template.target)
                except FileExistsError:
                    change.attempted = False
                    if not template.matches_target():
                        raise
            except Exception as exc:
                raise TemplateSaveError(template, exc) from exc

    def rollback(self) -> list[str]:
        errors: list[str] = []
        for change in reversed(self.changes):
            if not change.attempted:
                continue
            target = change.template.target
            try:
                if not target.is_symlink() and target.samefile(change.stage):
                    target.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append(f"{target.name}: {exc}")
                logger.opt(exception=exc).error("Configuration save rollback failed; target={!s}", target)
        self.cleanup()
        _remove_empty_directories(self.created_directories)
        return errors

    def cleanup(self) -> None:
        for change in self.changes:
            with suppress(OSError):
                change.stage.unlink(missing_ok=True)
