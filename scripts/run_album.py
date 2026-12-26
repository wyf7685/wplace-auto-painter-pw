"""Run Christmas Album alone or alongside the painter."""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--init", action="store_true", help="Create or validate event settings without a browser")
    modes.add_argument("--once", action="store_true", help="Run one cycle per selected account and exit")
    modes.add_argument(
        "--with-paint", action="store_true", help="Paint for all accounts and share selected sessions with the album"
    )
    args = parser.parse_args()

    import anyio
    from PySide6.QtCore import QLockFile

    from app.config import GlobalConfig
    from app.const import APP_NAME, DATA_DIR, LOGS_DIR, ensure_runtime_directories
    from app.i18n import lang
    from app.log import logger, setup_logging
    from app.wplace.album import CONFIG_FILE, AlbumConfig, run_album

    ensure_runtime_directories()
    lock = QLockFile(str(DATA_DIR / f".{APP_NAME}.lock"))
    if not lock.tryLock(0):
        parser.error("Another instance is using the data directory")
    try:
        config = AlbumConfig.load()
        print(f"Album settings: {CONFIG_FILE}")
        if args.init:
            return 0
        setup_logging(LOGS_DIR)
        lang.set_language(GlobalConfig.load().language)
        logger.opt(colors=True).info("Starting <g>Christmas Album</>")
        if args.with_paint:
            from app.wplace import run_painter

            return 0 if anyio.run(lambda: run_painter(album=config)) else 1
        return 0 if anyio.run(lambda: run_album(config, once=args.once)) else 1
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    except KeyboardInterrupt:
        logger.opt(colors=True).info("Christmas Album <y>stopped by user</>")
        return 130
    finally:
        lock.unlock()


if __name__ == "__main__":
    raise SystemExit(main())
