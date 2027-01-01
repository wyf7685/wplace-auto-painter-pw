import argparse
import builtins
import contextlib
import sys
from pathlib import Path
from time import perf_counter
lazy import multiprocessing

lazy import anyio

lazy from app import assets
lazy from app.bootstrap import initialize_runtime
lazy from app.config import load_runtime_config
lazy from app.const import APP_NAME, IS_FROZEN
lazy from app.gui import run_gui
lazy from app.log import log_archiving
lazy from app.version import get_version_display
lazy from app.wplace import run_painter


def _parse_args() -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--version", action="store_true")
    if IS_FROZEN:
        parser.add_argument("--check-assets", nargs="+", help=argparse.SUPPRESS)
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

    if IS_FROZEN and args.check_assets:
        try:
            assets.verify_bundle(*args.check_assets)
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
        return

    sys.argv[1:] = qt_args

    with contextlib.suppress(KeyboardInterrupt):
        if args.no_gui and not IS_FROZEN:
            initialize_runtime(startup_marks)
            load_runtime_config(startup=True)
            with log_archiving():
                anyio.run(run_painter)
        else:
            run_gui(ready_file=args.update_ready_file, startup_marks=startup_marks)


if __name__ == "__main__":
    main()
