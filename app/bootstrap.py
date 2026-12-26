import contextlib
from time import perf_counter

lazy from app.config import GlobalConfig, export_config_schema, migrate_legacy_config
lazy from app.const import LOGS_DIR, ensure_runtime_directories
lazy from app.i18n import lang
lazy from app.log import setup_logging


def initialize_runtime(startup_marks: list[tuple[str, float]] | None) -> None:
    """Initialize shared runtime state after the caller has secured the data directory."""

    def mark(stage: str) -> None:
        if startup_marks is not None:
            startup_marks.append((stage, perf_counter()))

    ensure_runtime_directories()
    mark("runtime_directories")
    setup_logging(LOGS_DIR)
    mark("logging")
    migrate_legacy_config()
    export_config_schema()
    mark("config_schema")
    lang.set_language(None)
    with contextlib.suppress(OSError, ValueError, TypeError):
        lang.set_language(GlobalConfig.load().language)
    mark("language_and_config")
