"""Publish immutable images without ever overwriting an existing directory entry."""

import errno
import os
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

lazy from bot7685_ext.wplace import template_dimensions

lazy from app import const
lazy from app.log import logger
lazy from app.schemas import TemplateConfig, UserConfig

lazy from .storage import write_temp_bytes


def is_template_id(name: str) -> bool:
    try:
        parsed = UUID(name)
        return parsed.version == 4 and str(parsed) == name
    except ValueError:
        return False


def prune_orphan_templates(users: list[UserConfig]) -> None:
    """Prune only at startup, when every user references a managed image."""
    directory = const.TEMPLATES_DIR
    if not users or not directory.is_dir(follow_symlinks=False) or directory.is_junction():
        return
    referenced = {user.template.file_id for user in users}
    if not all(is_template_id(name) for name in referenced):
        return
    try:
        # A referenced symlink also protects its target. A missing target aborts the scan.
        live = {TemplateConfig.path_for_id(name).resolve(strict=True) for name in referenced}
        root = directory.resolve(strict=True)
        for path in root.iterdir():
            if path in live or path.suffix != ".png" or not is_template_id(path.stem):
                continue
            if not path.is_file(follow_symlinks=False):
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.opt(exception=True).warning("Cannot remove orphan template; path={!s}", path)
    except OSError:
        logger.opt(exception=True).warning("Cannot scan orphan templates; directory={!s}", directory)


def read_image(path: Path) -> bytes:
    if not path.is_file():
        raise OSError(f"Not a regular template file: {path}")
    return path.read_bytes()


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

    @classmethod
    def from_content(cls, user_key: str, data: bytes) -> TemplatePlan:
        return cls(TemplateConfig.path_for_id(str(uuid4())), user_key, data)


def _config_identity(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.lstat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino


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


@dataclass(slots=True)
class TemplateChange:
    template: TemplatePlan
    stage: Path
    attempted: bool = False
    fallback_identity: tuple[int, int] | None = None

    def publish(self) -> None:
        self.attempted = True
        target = self.template.target
        try:
            os.link(self.stage, target)
        except OSError as exc:
            unsupported = exc.errno in {errno.ENOTSUP, errno.ENOSYS, errno.EPERM}
            if not unsupported and getattr(exc, "winerror", 0) not in {1, 50}:
                raise
            if os.name == "nt":
                # Windows rename is create-only; POSIX rename would overwrite a racing writer.
                self.fallback_identity = _config_identity(self.stage)
                self.stage.rename(target)
            else:
                with target.open("xb") as stream:
                    stat = os.fstat(stream.fileno())
                    self.fallback_identity = stat.st_dev, stat.st_ino
                    stream.write(self.template.data)

    def owns_target(self) -> bool:
        target = self.template.target
        if self.fallback_identity is None:
            return not target.is_symlink() and target.samefile(self.stage)
        return self.fallback_identity[1] != 0 and _config_identity(target) == self.fallback_identity


class TemplateSaveError(Exception):
    def __init__(self, template: TemplatePlan, error: Exception) -> None:
        super().__init__(str(error))
        self.template = template
        self.error = error


class TemplateTransaction:
    """Track ownership until commit so rollback only removes our own publications."""

    def __init__(self) -> None:
        self.changes: list[TemplateChange] = []
        self.created_directories: list[Path] = []
        self.rollback_errors: list[str] = []

    @contextmanager
    def publish(self, templates: tuple[TemplatePlan, ...]) -> Generator[None]:
        config_file = const.USERS_CONFIG_FILE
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
        directory = const.TEMPLATES_DIR
        try:
            self.created_directories = _created_directories(directory)
            directory.mkdir(parents=True, exist_ok=True)
            for template in templates:
                stage = write_temp_bytes(directory, prefix=".template.", suffix=".stage", data=template.data)
                self.changes.append(TemplateChange(template, stage))
        except Exception as exc:
            raise TemplateSaveError(template, exc) from exc

    def install(self) -> None:
        for change in self.changes:
            try:
                change.publish()
            except Exception as exc:
                if isinstance(exc, FileExistsError):
                    change.attempted = False
                raise TemplateSaveError(change.template, exc) from exc

    def rollback(self) -> list[str]:
        errors: list[str] = []
        for change in reversed(self.changes):
            if not change.attempted:
                continue
            target = change.template.target
            try:
                if change.owns_target():
                    target.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append(f"{target.name}: {exc}")
                logger.exception("Configuration save rollback failed; target={!s}", target)
        self.cleanup()
        for directory in self.created_directories:
            with suppress(OSError):
                directory.rmdir()
        return errors

    def cleanup(self) -> None:
        for change in self.changes:
            with suppress(OSError):
                change.stage.unlink(missing_ok=True)
