"""Build and validate save plans without mutating files."""

from dataclasses import dataclass
lazy import os
lazy from pathlib import Path, PureWindowsPath

lazy from bot7685_ext.wplace import template_dimensions

lazy from app.config import Config
lazy from app.i18n import tr
lazy from app.log import logger

lazy from ..session import ConfigEditSession, UserDraft
lazy from ..validation import ValidationIssue, validate_session
lazy from .result import SaveResult


def _source_for(user: UserDraft) -> str:
    value = user.fields.get(("_template_source",))
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _target_identity(path: Path) -> str:
    # Installation replaces the final directory entry, not its symlink referent.
    return os.path.normcase(str(path.parent.resolve() / path.name))


def image_dimensions(data: bytes) -> tuple[int, int] | None:
    try:
        width, height = template_dimensions(data)
    except Exception:
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


@dataclass(slots=True)
class TemplatePlan:
    target: Path
    file_id: str
    first_user_key: str
    source: str = ""
    source_identity: str | None = None
    import_user_key: str | None = None
    dimensions: tuple[int, int] | None = None
    data: bytes | None = None

    @property
    def user_key(self) -> str:
        return self.import_user_key if self.import_user_key is not None else self.first_user_key


@dataclass(frozen=True, slots=True)
class TemplateSelection:
    user_key: str
    template: TemplatePlan
    area: tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class SavePlan:
    """Keep first-target, first-import, and user order distinct for deterministic errors."""

    config: Config
    templates: tuple[TemplatePlan, ...]
    imports: tuple[TemplatePlan, ...]
    selections: tuple[TemplateSelection, ...]


def build_save_plan(snapshot: ConfigEditSession, templates_dir: Path) -> SavePlan | SaveResult:
    sources: list[str] = []
    for draft in snapshot.users:
        source = _source_for(draft)
        sources.append(source)
        if source:
            raw_file_id = draft.fields.get(("template", "file_id"))
            if not isinstance(raw_file_id, str) or not raw_file_id.strip():
                file_id = PureWindowsPath(source).stem
                if file_id:
                    draft.fields[("template", "file_id")] = file_id

    validated = validate_session(snapshot)
    if not validated.success or validated.config is None:
        return SaveResult(validated.issues or (ValidationIssue(None, (), tr("config.save.validation_failed")),))

    templates: dict[str, TemplatePlan] = {}
    imports: list[TemplatePlan] = []
    selections: list[TemplateSelection] = []
    issues: list[ValidationIssue] = []
    for draft, user, source in zip(snapshot.users, validated.config.users, sources, strict=True):
        file_id = user.template.file_id
        target = templates_dir / f"{file_id}.png"
        identity = _target_identity(target)
        template = templates.get(identity)
        if template is None:
            template = TemplatePlan(target, file_id, draft.key)
            templates[identity] = template
        if user.selected_area is not None:
            selections.append(TemplateSelection(draft.key, template, user.selected_area))
        if not source:
            continue
        try:
            source_identity = os.path.normcase(str(Path(source).resolve()))
        except OSError, RuntimeError:
            source_identity = os.path.normcase(str(Path.cwd() / source))
        if template.source_identity is not None and template.source_identity != source_identity:
            issues.append(ValidationIssue(draft.key, ("_template_source",), tr("config.save.template_import_conflict")))
            continue
        if template.source_identity is None:
            template.source = source
            template.source_identity = source_identity
            template.import_user_key = draft.key
            imports.append(template)

    if issues:
        return SaveResult(tuple(issues))
    return SavePlan(validated.config, tuple(templates.values()), tuple(imports), tuple(selections))


def _linked_import(path: Path, imports: dict[str, TemplatePlan]) -> TemplatePlan | None:
    # Stop at the first replaced entry, even if it is itself a symlink today.
    seen: set[str] = set()
    while path.is_symlink():
        path = path.parent / path.readlink()
        identity = _target_identity(path)
        if identity in imports:
            return imports[identity]
        if identity in seen:
            raise OSError("Circular template symlink")
        seen.add(identity)
    return None


def validate_templates(plan: SavePlan) -> tuple[ValidationIssue, ...]:
    issues: list[ValidationIssue] = []
    imports = {_target_identity(template.target): template for template in plan.imports}
    aliases: list[tuple[TemplatePlan, TemplatePlan]] = []
    for template in plan.templates:
        image_path = Path(template.source) if template.source else template.target
        issue_path = ("_template_source",) if template.source else ("template", "file_id")
        try:
            if not template.source and imports:
                replacement = _linked_import(image_path, imports)
                if replacement is not None:
                    aliases.append((template, replacement))
                    continue
            if not image_path.is_file():
                issues.append(ValidationIssue(template.user_key, issue_path, tr("config.save.template_read_failed")))
                continue
            data = image_path.read_bytes()
        except OSError as exc:
            logger.opt(exception=exc).error(
                "Failed to read template image; user_key={!r}, path={!s}", template.user_key, image_path
            )
            issues.append(ValidationIssue(template.user_key, issue_path, tr("config.save.template_read_failed")))
            continue
        dimensions = image_dimensions(data)
        if dimensions is None:
            issues.append(ValidationIssue(template.user_key, issue_path, tr("config.save.template_invalid")))
            continue
        template.dimensions = dimensions
        if template.source:
            template.data = data

    for alias, replacement in aliases:
        alias.dimensions = replacement.dimensions

    for selection in plan.selections:
        dimensions = selection.template.dimensions
        if dimensions is None:
            continue
        x, y, _, _ = selection.area
        width, height = dimensions
        if x >= width or y >= height:
            issues.append(
                ValidationIssue(
                    selection.user_key,
                    ("selected_area",),
                    tr("config.save.selected_area_no_overlap", width=width, height=height),
                )
            )
    return tuple(issues)
