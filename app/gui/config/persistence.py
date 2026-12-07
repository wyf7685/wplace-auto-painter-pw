from dataclasses import dataclass
lazy import os
lazy import tempfile
lazy from contextlib import suppress
lazy from pathlib import Path, PureWindowsPath

lazy from bot7685_ext.wplace import template_dimensions

lazy from app.config import export_config_schema
lazy from app.const import CONFIG_FILE
lazy from app.i18n import tr
lazy from app.log import logger

lazy from .session import ConfigEditSession, UserDraft
lazy from .validation import ValidationIssue, validate_session


@dataclass(frozen=True)
class SaveResult:
    issues: tuple[ValidationIssue, ...] = ()

    @property
    def success(self) -> bool:
        return not self.issues

    @property
    def error(self) -> str | None:
        return self.issues[0].message if self.issues else None


def _source_for(user: UserDraft) -> str:
    value = user.fields.get(("_template_source",))
    return value if isinstance(value, str) and value.strip() else ""


def _plain_file_id(file_id: str) -> bool:
    return (
        bool(file_id)
        and file_id not in {".", ".."}
        and "/" not in file_id
        and "\\" not in file_id
        and ":" not in file_id
        and "\0" not in file_id
        and Path(file_id).name == file_id
        and PureWindowsPath(file_id).name == file_id
    )


def _target_identity(templates_dir: Path, file_id: str) -> str:
    return os.path.normcase(str((templates_dir / f"{file_id}.png").resolve()))


def _image_dimensions(data: bytes) -> tuple[int, int] | None:
    try:
        width, height = template_dimensions(data)
    except Exception:
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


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


def _discard_temporary(paths: list[Path]) -> None:
    for path in paths:
        with suppress(OSError):
            path.unlink(missing_ok=True)


def save_session(
    snapshot: ConfigEditSession,
    *,
    config_file: Path,
    templates_dir: Path,
) -> SaveResult:
    issues: list[ValidationIssue] = []
    sources_by_user: list[str] = []

    for draft in snapshot.users:
        source = _source_for(draft)
        sources_by_user.append(source)
        if source:
            raw_file_id = draft.fields.get(("template", "file_id"))
            if not isinstance(raw_file_id, str) or not raw_file_id.strip():
                file_id = PureWindowsPath(source).stem
                if file_id:
                    draft.fields[("template", "file_id")] = file_id

    validated = validate_session(snapshot)
    if not validated.success or validated.config is None:
        if validated.issues:
            return SaveResult(validated.issues)
        return SaveResult((ValidationIssue(None, (), tr("config.save.validation_failed")),))

    config = validated.config
    users = list(zip(snapshot.users, config.users, strict=True))
    records: list[tuple[str, str, str, str]] = []
    target_paths: dict[str, Path] = {}
    file_id_for_target: dict[str, str] = {}
    source_for_target: dict[str, str] = {}
    source_key_for_target: dict[str, str] = {}
    import_owner_for_target: dict[str, str] = {}
    for (draft, user), source in zip(users, sources_by_user, strict=True):
        file_id = user.template.file_id
        if not _plain_file_id(file_id):
            issues.append(
                ValidationIssue(
                    draft.key,
                    ("template", "file_id"),
                    tr("config.save.template_file_id_invalid"),
                )
            )
            continue
        target = templates_dir / f"{file_id}.png"
        target_key = _target_identity(templates_dir, file_id)
        target_paths.setdefault(target_key, target)
        file_id_for_target.setdefault(target_key, file_id)
        records.append((draft.key, file_id, source, target_key))
        if not source:
            continue
        try:
            source_key = os.path.normcase(str(Path(source).resolve()))
        except OSError, RuntimeError:
            source_key = os.path.normcase(str(Path.cwd() / source))
        previous_key = source_key_for_target.get(target_key)
        if previous_key is not None and previous_key != source_key:
            issues.append(
                ValidationIssue(
                    draft.key,
                    ("_template_source",),
                    tr("config.save.template_import_conflict"),
                )
            )
            continue
        source_key_for_target[target_key] = source_key
        source_for_target.setdefault(target_key, source)
        import_owner_for_target.setdefault(target_key, draft.key)

    if issues:
        return SaveResult(tuple(issues))

    image_data: dict[str, bytes] = {}
    image_dimensions: dict[str, tuple[int, int]] = {}
    checked_targets: set[str] = set()
    for _, _, _, target_key in records:
        if target_key in checked_targets:
            continue
        checked_targets.add(target_key)
        source = source_for_target.get(target_key)
        image_path = Path(source) if source else target_paths[target_key]
        key = import_owner_for_target.get(target_key)
        if key is None:
            key = next(
                (draft_key for draft_key, _, _, current_target in records if current_target == target_key),
                None,
            )
        try:
            data = image_path.read_bytes()
        except OSError as exc:
            logger.opt(exception=exc).error("Failed to read template image; user_key={!r}, path={!s}", key, image_path)
            issue_path = ("_template_source",) if source else ("template", "file_id")
            issues.append(ValidationIssue(key, issue_path, tr("config.save.template_read_failed")))
            continue
        dimensions = _image_dimensions(data)
        if dimensions is None:
            issue_path = ("_template_source",) if source else ("template", "file_id")
            issues.append(ValidationIssue(key, issue_path, tr("config.save.template_invalid")))
            continue
        if source:
            image_data[target_key] = data
        image_dimensions[target_key] = dimensions

    for draft, user in users:
        target_key = _target_identity(templates_dir, user.template.file_id)
        dimensions = image_dimensions.get(target_key)
        selected = user.selected_area
        if dimensions is None or selected is None:
            continue
        x, y, _, _ = selected
        width, height = dimensions
        if x >= width or y >= height:
            issues.append(
                ValidationIssue(
                    draft.key,
                    ("selected_area",),
                    tr("config.save.selected_area_no_overlap", width=width, height=height),
                )
            )

    if issues:
        return SaveResult(tuple(issues))

    imported_targets = tuple(source_for_target)
    missing_directories: list[Path] = []
    stage_paths: list[Path] = []
    stage_for_target: dict[str, Path] = {}
    backup_paths: list[Path] = []
    rollback_errors: list[str] = []
    attempted: list[tuple[str, Path, Path | None, Path]] = []
    current_target_key = ""
    current_file_id = ""
    try:
        if imported_targets:
            current_target_key = imported_targets[0]
            current_file_id = file_id_for_target[current_target_key]
            missing_directories = _created_directories(templates_dir)
            templates_dir.mkdir(parents=True, exist_ok=True)
            for target_key in imported_targets:
                current_target_key = target_key
                current_file_id = file_id_for_target[target_key]
                stage = _write_temp(
                    templates_dir,
                    prefix=f".{current_file_id}.",
                    suffix=".stage",
                    data=image_data[target_key],
                )
                stage_paths.append(stage)
                stage_for_target[target_key] = stage
                staged_dimensions = _image_dimensions(stage.read_bytes())
                if staged_dimensions is None or staged_dimensions != image_dimensions[target_key]:
                    raise ValueError("Staged template image verification failed.")

            for target_key in imported_targets:
                current_target_key = target_key
                current_file_id = file_id_for_target[target_key]
                target = target_paths[target_key]
                backup: Path | None = None
                if target.exists() or target.is_symlink():
                    backup = _write_temp(
                        templates_dir,
                        prefix=f".{current_file_id}.",
                        suffix=".backup",
                        data=target.read_bytes(),
                    )
                    backup_paths.append(backup)
                stage = stage_for_target[target_key]
                attempted.append((target_key, target, backup, stage))
                stage.replace(target)

        current_target_key = ""
        current_file_id = ""
        config.save(path=config_file)
    except Exception as exc:
        failed_target_key = current_target_key
        failed_file_id = current_file_id
        failed_key = import_owner_for_target.get(failed_target_key) if failed_target_key else None
        failed_path = ("template", "file_id") if failed_target_key else ()
        message = (
            tr("config.save.template_stage_failed", detail=str(exc))
            if failed_target_key
            else tr("config.save.failed", detail=str(exc))
        )
        if isinstance(exc, OSError):
            logger.opt(exception=exc).error(
                "Configuration save file operation failed; user_key={!r}, config_file={!s}, template_file_id={!r}",
                failed_key,
                config_file,
                failed_file_id or None,
            )
        preserve_backups: set[Path] = set()
        for target_key, target, backup, stage in reversed(attempted):
            try:
                if backup is not None:
                    backup.replace(target)
                    if backup in backup_paths:
                        backup_paths.remove(backup)
                elif not stage.exists():
                    target.unlink(missing_ok=True)
            except Exception as rollback_exc:
                backup_detail = f" (backup: {backup})" if backup is not None else ""
                rollback_errors.append(f"{target.name}{backup_detail}: {rollback_exc}")
                if isinstance(rollback_exc, OSError):
                    logger.opt(exception=rollback_exc).error(
                        "Configuration save rollback failed; user_key={!r}, target={!s}, backup={!s}",
                        import_owner_for_target.get(target_key),
                        target,
                        backup,
                    )
                if backup is not None:
                    preserve_backups.add(backup)
        _discard_temporary(stage_paths)
        _discard_temporary([path for path in backup_paths if path not in preserve_backups])
        _remove_empty_directories(missing_directories)
        if rollback_errors:
            message += " " + tr("config.save.rollback_failed", detail="; ".join(rollback_errors))
        return SaveResult((ValidationIssue(failed_key, failed_path, message),))

    if config_file == CONFIG_FILE:
        export_config_schema()
    _discard_temporary(stage_paths)
    _discard_temporary(backup_paths)
    return SaveResult()
