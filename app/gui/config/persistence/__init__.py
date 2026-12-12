"""Preflight configuration saves, publish immutable templates, then commit the configuration."""

lazy from pathlib import Path

lazy from app.config import export_config_schema, users_lock
lazy from app.const import GLOBAL_CONFIG_FILE, USERS_CONFIG_FILE
lazy from app.i18n import tr
lazy from app.log import logger
lazy from app.template_store import TemplateSaveError, TemplateTransaction

from .result import SaveResult, SaveScope
lazy from ..session import ConfigEditSession
lazy from ..validation import ValidationIssue, validate_globals
lazy from .credentials import merge_credentials
lazy from .plan import build_save_plan

__all__ = ["SaveResult", "SaveScope", "save_session"]


def _save_failure(exc: Exception, rollback_errors: list[str], config_file: Path, saved: SaveResult) -> SaveResult:
    template = exc.template if isinstance(exc, TemplateSaveError) else None
    error = exc.error if isinstance(exc, TemplateSaveError) else exc
    user_key = template.import_user_key if template is not None else None
    issue_path = ("_template_source",) if template is not None else ()
    message_key = "config.save.template_stage_failed" if template is not None else "config.save.failed"
    message = tr(message_key, detail=str(error))
    if isinstance(error, OSError):
        logger.opt(exception=error).error(
            "Configuration save file operation failed; user_key={!r}, config_file={!s}, template_file_id={!r}",
            user_key,
            config_file,
            template.target.stem if template is not None else None,
        )
    if rollback_errors:
        message += " " + tr("config.save.rollback_failed", detail="; ".join(rollback_errors))
    if saved.saved_scopes:
        message = tr("config.save.partial") + " " + message
    return SaveResult((ValidationIssue(user_key, issue_path, message),), saved.saved_scopes)


def save_session(
    snapshot: ConfigEditSession,
    *,
    global_file: Path,
    users_file: Path,
    templates_dir: Path,
    scope: SaveScope = "all",
) -> SaveResult:
    save_globals = scope == "global" or (scope in ("all", "start") and snapshot.has_global_changes())
    save_users = scope == "users" or (scope in ("all", "start") and snapshot.has_users_changes())
    issues: list[ValidationIssue] = []
    globals_config = None
    if save_globals or scope == "start":
        validated = validate_globals(snapshot)
        globals_config = validated.config
        if not validated.success or globals_config is None:
            issues.extend(validated.issues or (ValidationIssue(None, (), tr("config.save.validation_failed")),))

    saved = SaveResult()
    if save_users or scope == "start":
        if scope == "start" and not snapshot.users:
            issues.append(ValidationIssue(None, (), tr("config.save.no_users")))
        with users_lock:
            try:
                conflicts = merge_credentials(snapshot, users_file)
            except (OSError, TypeError, ValueError) as exc:
                return _save_failure(exc, [], users_file, saved)
            if conflicts:
                return SaveResult((*issues, *conflicts))
            plan = build_save_plan(snapshot, templates_dir)
            if isinstance(plan, SaveResult):
                return SaveResult((*issues, *plan.issues))
            if save_users and not issues:
                transaction = TemplateTransaction(templates_dir)
                try:
                    with transaction.publish(plan.imports, users_file):
                        plan.config.save(path=users_file)
                except Exception as exc:
                    return _save_failure(exc, transaction.rollback_errors, users_file, saved)
                saved = SaveResult(saved_scopes=frozenset({"users"}))

    if issues:
        return SaveResult(tuple(issues))
    if save_globals and globals_config is not None:
        try:
            globals_config.save(path=global_file)
        except Exception as exc:
            return _save_failure(exc, [], global_file, saved)
        saved = SaveResult(saved_scopes=frozenset((*saved.saved_scopes, "global")))

    if (save_users and users_file == USERS_CONFIG_FILE) or (save_globals and global_file == GLOBAL_CONFIG_FILE):
        export_config_schema()
    return saved
