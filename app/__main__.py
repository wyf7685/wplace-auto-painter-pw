lazy import argparse
lazy import builtins
lazy import contextlib
lazy import sys
lazy from pathlib import Path
lazy from time import perf_counter

lazy import anyio

lazy from app.config import GlobalConfig, export_config_schema, load_runtime_config, migrate_legacy_config
lazy from app.const import APP_NAME, IS_FROZEN, ensure_runtime_directories
lazy from app.gui import run_gui
lazy from app.i18n import lang
lazy from app.log import log_archiving
lazy from app.version import get_version_display
lazy from app.wplace import run_painter


def main(startup_marks: list[tuple[str, float]] | None = None) -> None:
    vars(builtins)["print"] = lambda *_a, **_k: None
    marks = [("python_entry", perf_counter())] if startup_marks is None else startup_marks
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--version", action="store_true")
    p.add_argument("--no-gui", action="store_true")
    p.add_argument("--update-ready-file", type=Path, help=argparse.SUPPRESS)
    args, sys.argv[1:] = p.parse_known_args()
    if args.version:
        sys.stdout.write(f"{APP_NAME} {get_version_display()}\n")
        return
    ensure_runtime_directories()
    migrate_legacy_config()
    marks.append(("runtime_directories", perf_counter()))
    export_config_schema()
    marks.append(("config_schema", perf_counter()))
    lang.set_language(None)
    with contextlib.suppress(Exception):
        lang.set_language(GlobalConfig.load().language)
    marks.append(("language_and_config", perf_counter()))
    with contextlib.suppress(KeyboardInterrupt):
        if args.no_gui and not IS_FROZEN:
            load_runtime_config(startup=True)
            with log_archiving():
                anyio.run(run_painter)
        else:
            run_gui(ready_file=args.update_ready_file, startup_marks=marks)


if __name__ == "__main__":
    main()
