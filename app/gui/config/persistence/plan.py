"""Build and validate save plans without mutating files."""

from dataclasses import dataclass
lazy from hashlib import sha256
lazy from pathlib import Path

lazy from app.config import Config
lazy from app.i18n import tr
lazy from app.log import logger
lazy from app.template_store import TemplatePlan, image_dimensions

lazy from ..session import ConfigEditSession, UserDraft
lazy from ..validation import ValidationIssue, validate_session
lazy from .result import SaveResult


def _source_for(user: UserDraft) -> str:
    value = user.fields.get(("_template_source",))
    return value.strip() if isinstance(value, str) and value.strip() else ""


@dataclass(frozen=True, slots=True)
class SavePlan:
    config: Config
    imports: tuple[TemplatePlan, ...]


def _read_image(path: Path, user_key: str) -> bytes | ValidationIssue:
    try:
        if path.is_file():
            return path.read_bytes()
    except OSError as exc:
        logger.opt(exception=exc).error("Failed to read template image; user_key={!r}, path={!s}", user_key, path)
    return ValidationIssue(user_key, ("_template_source",), tr("config.save.template_read_failed"))


def build_save_plan(snapshot: ConfigEditSession, templates_dir: Path) -> SavePlan | SaveResult:
    # Resolve all imports first: a user without a source may reference a later import.
    sources: dict[Path, TemplatePlan] = {}
    imports: dict[Path, TemplatePlan] = {}
    dimensions: dict[Path, tuple[int, int]] = {}
    issues: list[ValidationIssue] = []
    for draft in snapshot.users:
        source = _source_for(draft)
        if not source:
            continue
        path = Path(source)
        if path in sources:
            draft.fields[("template", "file_id")] = sources[path].target.stem
            continue
        data = _read_image(path, draft.key)
        if isinstance(data, ValidationIssue):
            issues.append(data)
            continue
        file_id = sha256(data).hexdigest()
        target = templates_dir / f"{file_id}.png"
        previous = imports.get(target)
        if previous is None:
            size = image_dimensions(data)
            if size is None:
                issues.append(ValidationIssue(draft.key, ("_template_source",), tr("config.save.template_invalid")))
                continue
            dimensions[target] = size
            imports[target] = TemplatePlan(target, draft.key, data)
        elif previous.data != data:
            issues.append(ValidationIssue(draft.key, ("_template_source",), tr("config.save.template_import_conflict")))
            continue
        sources[path] = imports[target]
        draft.fields[("template", "file_id")] = file_id

    if issues:
        return SaveResult(tuple(issues))
    validated = validate_session(snapshot)
    if not validated.success or validated.config is None:
        return SaveResult(validated.issues or (ValidationIssue(None, (), tr("config.save.validation_failed")),))

    pending: list[TemplatePlan] = []
    for target, template in imports.items():
        try:
            if not target.exists(follow_symlinks=False):
                pending.append(template)
            elif not template.matches_target(sources.get(target)):
                issues.append(
                    ValidationIssue(
                        template.import_user_key, ("_template_source",), tr("config.save.template_import_conflict")
                    )
                )
        except OSError as exc:
            logger.opt(exception=exc).error("Failed to compare template image; path={!s}", target)
            issues.append(
                ValidationIssue(template.import_user_key, ("_template_source",), tr("config.save.template_read_failed"))
            )

    for draft, user in zip(snapshot.users, validated.config.users, strict=True):
        target = templates_dir / f"{user.template.file_id}.png"
        if target in sources and target not in dimensions:
            dimensions[target] = dimensions[sources[target].target]
        if target not in dimensions:
            data = _read_image(target, draft.key)
            if isinstance(data, ValidationIssue):
                issues.append(data)
                continue
            size = image_dimensions(data)
            if size is None:
                issues.append(ValidationIssue(draft.key, ("_template_source",), tr("config.save.template_invalid")))
                continue
            dimensions[target] = size
        if user.selected_area is None:
            continue
        x, y, _, _ = user.selected_area
        width, height = dimensions[target]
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
    return SavePlan(validated.config, tuple(pending))
