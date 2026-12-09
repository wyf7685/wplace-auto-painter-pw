"""Preflight configuration saves before installing templates with compensating rollback.

The plan module performs preflight without file mutations. The transaction module
owns staged files, backups, and recovery; this entry point commits the configuration.
"""

lazy from pathlib import Path

lazy from app.config import export_config_schema
lazy from app.const import CONFIG_FILE
lazy from app.i18n import tr
lazy from app.log import logger

from .result import SaveResult
lazy from ..session import ConfigEditSession
lazy from ..validation import ValidationIssue
lazy from .plan import build_save_plan, validate_templates
lazy from .transaction import TemplateSaveError, TemplateTransaction

__all__ = ["SaveResult", "save_session"]


def _save_failure(exc: Exception, transaction: TemplateTransaction, config_file: Path) -> SaveResult:
    template = exc.template if isinstance(exc, TemplateSaveError) else None
    error = exc.error if isinstance(exc, TemplateSaveError) else exc
    user_key = template.import_user_key if template is not None else None
    issue_path = ("template", "file_id") if template is not None else ()
    message_key = "config.save.template_stage_failed" if template is not None else "config.save.failed"
    message = tr(message_key, detail=str(error))
    if isinstance(error, OSError):
        logger.opt(exception=error).error(
            "Configuration save file operation failed; user_key={!r}, config_file={!s}, template_file_id={!r}",
            user_key,
            config_file,
            template.file_id if template is not None else None,
        )
    rollback_errors = transaction.rollback()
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
    issues = validate_templates(plan)
    if issues:
        return SaveResult(issues)

    transaction = TemplateTransaction(templates_dir)
    try:
        transaction.stage(plan.imports)
        transaction.install()
        plan.config.save(path=config_file)
    except Exception as exc:
        return _save_failure(exc, transaction, config_file)

    if config_file == CONFIG_FILE:
        export_config_schema()
    transaction.cleanup()
    return SaveResult()
