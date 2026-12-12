"""Preflight configuration saves, publish immutable templates, then commit the configuration."""

lazy from pathlib import Path

lazy from app.config import export_config_schema
lazy from app.const import CONFIG_FILE
lazy from app.i18n import tr
lazy from app.log import logger
lazy from app.template_store import TemplateSaveError, TemplateTransaction

from .result import SaveResult
lazy from ..session import ConfigEditSession
lazy from ..validation import ValidationIssue
lazy from .plan import build_save_plan

__all__ = ["SaveResult", "save_session"]


def _save_failure(exc: Exception, rollback_errors: list[str], config_file: Path) -> SaveResult:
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
    return SaveResult((ValidationIssue(user_key, issue_path, message),))


def save_session(
    snapshot: ConfigEditSession,
    *,
    config_file: Path,
    templates_dir: Path,
) -> SaveResult:
    plan = build_save_plan(snapshot, templates_dir)
    if isinstance(plan, SaveResult):
        return plan

    transaction = TemplateTransaction(templates_dir)
    try:
        with transaction.publish(plan.imports, config_file):
            plan.config.save(path=config_file)
    except Exception as exc:
        return _save_failure(exc, transaction.rollback_errors, config_file)

    if config_file == CONFIG_FILE:
        export_config_schema()
    return SaveResult()
