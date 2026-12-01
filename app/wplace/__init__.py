lazy from collections.abc import Callable

lazy from app.browser import create_playwright_context
lazy from app.config import ensure_config_ready
lazy from app.exception import AppException
lazy from app.log import logger
lazy from app.version import get_app_version

lazy from .paint import setup_paint


async def run_painter(on_user_failed: Callable[[str], None] | None = None) -> bool:
    logger.opt(colors=True).info(f"Starting painter loop (version=<c>{get_app_version()}</>)")

    ensure_config_ready()

    failed = False
    try:
        async with create_playwright_context():
            failed = not await setup_paint(on_user_failed)

    except* KeyboardInterrupt:
        logger.info("Received keyboard interrupt, shutting down...")
    except* AppException:
        failed = True
        logger.exception("Uncaught application exception occurred")
    except* Exception:
        failed = True
        logger.exception("Unexpected error occurred")
    finally:
        logger.info("Painter stopped")

    return not failed


__all__ = ["run_painter"]
