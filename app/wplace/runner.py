from collections.abc import Callable

lazy import anyio

lazy from app.browser import create_playwright_context
lazy from app.config import UsersConfig, ensure_config_ready
lazy from app.exception import AppException
lazy from app.log import logger
lazy from app.schemas import UserConfig
lazy from app.version import get_app_version

lazy from .progress import PaintPhase, PaintSnapshot, ProgressCallback
lazy from .session import UserSession


async def setup_paint(
    on_user_failed: Callable[[str], None] | None = None, *, on_progress: ProgressCallback | None = None
) -> bool:
    failed = False

    async def run_user(user: UserConfig) -> None:
        nonlocal failed
        with logger.contextualize(user_id=user.identifier):
            logger.info("Starting paint loop")
            try:
                await UserSession(user, on_progress=on_progress).run()
            except Exception:
                failed = True
                logger.exception("Paint loop failed")
                if on_user_failed is not None:
                    on_user_failed(user.identifier)

    users = UsersConfig.load().users
    if on_progress is not None:
        for user in users:
            on_progress(
                PaintSnapshot(identifier=user.identifier, minimum=user.min_paint_charges, phase=PaintPhase.QUEUED)
            )
    async with anyio.create_task_group() as tg:
        for index, user in enumerate(users):
            if index:
                await anyio.sleep(30)
            tg.start_soon(run_user, user)

    return not failed


async def run_painter(
    on_user_failed: Callable[[str], None] | None = None, *, on_progress: ProgressCallback | None = None
) -> bool:
    logger.opt(colors=True).info(f"Starting painter loop (version=<c>{get_app_version()}</>)")
    ensure_config_ready()

    failed = False
    try:
        async with create_playwright_context():
            failed = not await setup_paint(on_user_failed, on_progress=on_progress)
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
