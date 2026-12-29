"""Preflight configuration saves, publish immutable templates, then commit the configuration."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

lazy from app.config import (
    TemplatePlan,
    TemplateSaveError,
    TemplateTransaction,
    UsersConfig,
    image_dimensions,
    read_image,
    users_lock,
)
lazy from app.i18n import LocalizedText, tr_lazy
lazy from app.log import logger

from .sections import SECTIONS, Section
lazy from .fields import USER_FIELD_BY_PATH
lazy from .session import ConfigEditSession, SaveSnapshot, UserDraft, sync_user_credentials
lazy from .validation import ValidationIssue, validate_globals, validate_users

__all__ = ["SaveIntent", "SaveRequest", "SaveResult", "save_session"]

type SaveIntent = Section | Literal["all", "start", "album_start"]


@dataclass(frozen=True, slots=True)
class SaveRequest:
    intent: SaveIntent
    write: tuple[Section, ...]
    runtime_active: bool

    @property
    def check(self) -> tuple[Section, ...]:
        return SECTIONS if self.intent in ("start", "album_start") else self.write

    @classmethod
    def resolve(cls, session: ConfigEditSession, intent: SaveIntent, *, runtime_active: bool = False) -> SaveRequest:
        if isinstance(intent, Section):
            return cls(intent, (intent,), runtime_active)
        if intent not in ("all", "start", "album_start"):
            raise TypeError("Expected a Section or a composite save intent")
        sections: list[Section] = []
        if session.has_global_changes():
            sections.append(Section.GLOBAL)
        if session.has_users_changes():
            sections.append(Section.USERS)
        return cls(intent, tuple(sections), runtime_active)


@dataclass(frozen=True)
class SaveResult:
    issues: tuple[ValidationIssue, ...] = ()
    saved_scopes: frozenset[Section] = frozenset()

    @property
    def success(self) -> bool:
        return not self.issues

    @property
    def error(self) -> str | None:
        return self.issues[0].message if self.issues else None


@dataclass(frozen=True, slots=True)
class _SavePlan:
    config: UsersConfig
    imports: tuple[TemplatePlan, ...]


def _source_for(user: UserDraft) -> str:
    value = user.fields.get(("_template_source",))
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _read_template_image(path: Path, user_key: str) -> tuple[bytes, tuple[int, int]] | ValidationIssue:
    try:
        data = read_image(path)
    except OSError:
        logger.exception("Failed to read template image; user_key={!r}, path={!s}", user_key, path)
        return ValidationIssue(user_key, ("_template_source",), tr_lazy("config.template.read_failed"))
    size = image_dimensions(data)
    if size is None:
        return ValidationIssue(user_key, ("_template_source",), tr_lazy("config.template.invalid"))
    return data, size


def _build_save_plan(snapshot: SaveSnapshot, templates_dir: Path) -> _SavePlan | SaveResult:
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
            loaded = _read_template_image(path, draft.key)
            if isinstance(loaded, ValidationIssue):
                issues.append(loaded)
                continue
            sources[path], dimensions[path] = loaded
        plan = TemplatePlan.from_content(templates_dir, draft.key, sources[path])
        if plan.target.exists(follow_symlinks=False) or plan.target in dimensions:
            issues.append(
                ValidationIssue(draft.key, ("_template_source",), tr_lazy("config.save.template_import_conflict"))
            )
            continue
        imports.append(plan)
        dimensions[plan.target] = dimensions[path]
        draft.fields[("template", "file_id")] = plan.target.stem

    validated = validate_users(snapshot)
    failed_sources = {issue.user_key for issue in issues}
    # A failed import already explains why the stored file ID cannot be used.
    issues.extend(
        issue
        for issue in validated.issues
        if issue.path != ("_template_source",) or issue.user_key not in failed_sources
    )
    blocked = {(issue.user_key, issue.path) for issue in issues}
    for index, draft in enumerate(snapshot.users):
        if (draft.key, ("_template_source",)) in blocked:
            continue
        if validated.config is not None:
            user = validated.config.users[index]
            file_id = user.template.file_id
            area = user.selected_area
        else:
            # Unrelated model errors must not hide valid fields' image checks.
            file_id = draft.fields[("template", "file_id")]
            assert isinstance(file_id, str)
            file_id = file_id.strip()
            area = None
            if (draft.key, ("selected_area",)) not in blocked:
                parsed = USER_FIELD_BY_PATH[("selected_area",)].to_config(draft.fields[("selected_area",)])
                if isinstance(parsed, list):
                    area = parsed
        target = templates_dir / f"{file_id}.png"
        if target not in dimensions:
            loaded = _read_template_image(target, draft.key)
            if isinstance(loaded, ValidationIssue):
                issues.append(loaded)
                continue
            _, dimensions[target] = loaded
        if area is not None:
            x, y, _, _ = area
            assert isinstance(x, int)
            assert isinstance(y, int)
            width, height = dimensions[target]
            if x >= width or y >= height:
                issues.append(
                    ValidationIssue(
                        draft.key,
                        ("selected_area",),
                        tr_lazy("config.save.selected_area_no_overlap", width=width, height=height),
                        code="area_no_overlap",
                    )
                )
    if issues:
        return SaveResult(tuple(issues))
    assert validated.config is not None
    return _SavePlan(validated.config, tuple(imports))


def _save_failure(exc: Exception, rollback_errors: list[str], config_file: Path, saved: SaveResult) -> SaveResult:
    template = exc.template if isinstance(exc, TemplateSaveError) else None
    error = exc.error if isinstance(exc, TemplateSaveError) else exc
    user_key = template.import_user_key if template is not None else None
    issue_path = ("_template_source",) if template is not None else ()
    message_key = "config.save.template_stage_failed" if template is not None else "config.save.failed"
    messages: list[LocalizedText] = []
    if saved.saved_scopes:
        messages.append(tr_lazy("config.save.partial"))
    messages.append(tr_lazy(message_key, detail=str(error)))
    if isinstance(error, OSError):
        logger.opt(exception=error).error(
            "Configuration save file operation failed; user_key={!r}, config_file={!s}, template_file_id={!r}",
            user_key,
            config_file,
            template.target.stem if template is not None else None,
        )
    if rollback_errors:
        messages.append(tr_lazy("config.save.rollback_failed", detail="; ".join(rollback_errors)))
    return SaveResult((ValidationIssue(user_key, issue_path, tuple(messages)),), saved.saved_scopes)


def save_session(
    snapshot: SaveSnapshot,
    *,
    global_file: Path,
    users_file: Path,
    templates_dir: Path,
    request: SaveRequest,
) -> SaveResult:
    issues: list[ValidationIssue] = []
    globals_config = None
    if Section.GLOBAL in request.check:
        validated = validate_globals(snapshot)
        globals_config = validated.config
        if not validated.success or globals_config is None:
            issues.extend(validated.issues or (ValidationIssue(None, (), tr_lazy("config.save.validation_failed")),))

    saved = SaveResult()
    if Section.USERS in request.check:
        if request.intent in ("start", "album_start") and not snapshot.users:
            issues.append(ValidationIssue(None, (), tr_lazy("config.save.no_users")))
        with users_lock:
            if request.runtime_active:
                sync_user_credentials(snapshot.users, UsersConfig.committed_credentials(users_file))
            if request.intent == "album_start" and Section.USERS not in request.write:
                # Album-only starts do not paint, so clean users only need structural validation.
                validated_users = validate_users(snapshot)
                if not validated_users.success:
                    issues.extend(
                        validated_users.issues or (ValidationIssue(None, (), tr_lazy("config.save.validation_failed")),)
                    )
            else:
                plan = _build_save_plan(snapshot, templates_dir)
                if isinstance(plan, SaveResult):
                    return SaveResult((*issues, *plan.issues))
                if Section.USERS in request.write and not issues:
                    transaction = TemplateTransaction(templates_dir)
                    try:
                        with transaction.publish(plan.imports, users_file):
                            plan.config.save(path=users_file)
                    except Exception as exc:
                        return _save_failure(exc, transaction.rollback_errors, users_file, saved)
                    saved = SaveResult(saved_scopes=frozenset({Section.USERS}))

    if issues:
        return SaveResult(tuple(issues))
    if Section.GLOBAL in request.write and globals_config is not None:
        try:
            globals_config.save(path=global_file)
        except Exception as exc:
            return _save_failure(exc, [], global_file, saved)
        saved = SaveResult(saved_scopes=frozenset((*saved.saved_scopes, Section.GLOBAL)))

    return saved
