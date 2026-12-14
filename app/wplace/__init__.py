lazy from collections.abc import Callable

lazy from app.browser import create_playwright_context
lazy from app.config import ensure_config_ready
lazy from app.log import logger
lazy from app.version import get_app_version

lazy from .paint import setup_paint


async def run_painter(on_user_failed: Callable[[str], None] | None = None) -> bool:
    logger.opt(colors=True).info("Starting painter loop (version=<c>{}</>)", get_app_version())
    ensure_config_ready()
    ok = True
    try:
        async with create_playwright_context():
            ok = await setup_paint(on_user_failed)
    except* KeyboardInterrupt:
        logger.info("Received keyboard interrupt, shutting down...")
    except* Exception:
        ok = False
        logger.exception("Unhandled error in painter loop")
    finally:
        logger.info("Painter stopped")
    return ok
