"""Build and validate save plans without mutating files."""

from dataclasses import dataclass
lazy from pathlib import Path

lazy from app.config import UsersConfig
lazy from app.i18n import tr
lazy from app.log import logger
lazy from app.template_store import TemplatePlan, image_dimensions, read_image

lazy from ..session import ConfigEditSession, UserDraft
lazy from ..validation import ValidationIssue, validate_users
lazy from .result import SaveResult


def _source_for(user: UserDraft) -> str:
    value = user.fields.get(("_template_source",))
    return value.strip() if isinstance(value, str) and value.strip() else ""


@dataclass(frozen=True, slots=True)
class SavePlan:
    config: UsersConfig
    imports: tuple[TemplatePlan, ...]


def _read_image(path: Path, user_key: str) -> bytes | ValidationIssue:
    try:
        return read_image(path)
    except OSError as exc:
        logger.opt(exception=exc).error("Failed to read template image; user_key={!r}, path={!s}", user_key, path)
    return ValidationIssue(user_key, ("_template_source",), tr("config.save.template_read_failed"))


def build_save_plan(snapshot: ConfigEditSession, templates_dir: Path) -> SavePlan | SaveResult:
    sources: dict[Path, bytes] = {}
    imports: list[TemplatePlan] = []
    dimensions: dict[Path, tuple[int, int]] = {}
    issues: list[ValidationIssue] = []
    for draft in snapshot.users:
        source = _source_for(draft)
        if not source:
            continue
        path = Path(source)
        if path not in sources:
            data = _read_image(path, draft.key)
            if isinstance(data, ValidationIssue):
                issues.append(data)
                continue
            size = image_dimensions(data)
            if size is None:
                issues.append(ValidationIssue(draft.key, ("_template_source",), tr("config.save.template_invalid")))
                continue
            dimensions[path] = size
            sources[path] = data
        plan = TemplatePlan.from_content(templates_dir, draft.key, sources[path])
        if plan.target.exists(follow_symlinks=False) or plan.target in dimensions:
            issues.append(ValidationIssue(draft.key, ("_template_source",), tr("config.save.template_import_conflict")))
            continue
        imports.append(plan)
        dimensions[plan.target] = dimensions[path]
        draft.fields[("template", "file_id")] = plan.target.stem

    if issues:
        return SaveResult(tuple(issues))
    validated = validate_users(snapshot)
    if not validated.success or validated.config is None:
        return SaveResult(validated.issues or (ValidationIssue(None, (), tr("config.save.validation_failed")),))

    for draft, user in zip(snapshot.users, validated.config.users, strict=True):
        target = templates_dir / f"{user.template.file_id}.png"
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
    return SavePlan(validated.config, tuple(imports))
