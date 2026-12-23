import argparse
import builtins
import contextlib
import sys
from pathlib import Path
from time import perf_counter
lazy import multiprocessing

lazy import anyio

lazy from app.config import GlobalConfig, export_config_schema, load_runtime_config, migrate_legacy_config
lazy from app.const import APP_NAME, IS_FROZEN, LOGS_DIR, ensure_runtime_directories
lazy from app.gui import run_gui
lazy from app.i18n import lang
lazy from app.log import log_archiving, setup_logging
lazy from app.version import get_version_display
lazy from app.wplace import run_painter


def _parse_args() -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--no-gui", action="store_true")
    parser.add_argument("--update-ready-file", type=Path, help=argparse.SUPPRESS)
    return parser.parse_known_args()


def main(startup_marks: list[tuple[str, float]] | None = None) -> None:
    if IS_FROZEN:
        # Handle PyInstaller's multiprocessing helper subprocesses (e.g. resource_tracker
        # spawned by loguru enqueue=True on Linux) before altering builtins or sys.argv.
        multiprocessing.freeze_support()

    # qfluentwidgets.common.config has a print statement, suppress it
    # also, we never use print in this application, just disable it globally
    setattr(builtins, "print", lambda *_args, **_kwargs: None)  # noqa: B010

    if startup_marks is None:
        startup_marks = [("python_entry", perf_counter())]

    args, qt_args = _parse_args()
    if args.version:
        sys.stdout.write(f"{APP_NAME} {get_version_display()}\n")
        return

    ensure_runtime_directories()
    startup_marks.append(("runtime_directories", perf_counter()))
    setup_logging(LOGS_DIR)
    startup_marks.append(("logging", perf_counter()))
    migrate_legacy_config()

    export_config_schema()
    startup_marks.append(("config_schema", perf_counter()))
    lang.set_language(None)
    with contextlib.suppress(Exception):
        lang.set_language(GlobalConfig.load().language)
    startup_marks.append(("language_and_config", perf_counter()))
    sys.argv[1:] = qt_args

    with contextlib.suppress(KeyboardInterrupt):
        if args.no_gui and not IS_FROZEN:
            load_runtime_config(startup=True)
            with log_archiving():
                anyio.run(run_painter)
        else:
            run_gui(ready_file=args.update_ready_file, startup_marks=startup_marks)


if __name__ == "__main__":
    main()
