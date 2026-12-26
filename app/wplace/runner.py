from collections.abc import Callable
from typing import TYPE_CHECKING

lazy import anyio

lazy from app.browser import create_playwright_context
lazy from app.config import UsersConfig, ensure_config_ready
lazy from app.exception import AppException
lazy from app.log import logger
lazy from app.schemas import UserConfig
lazy from app.version import get_app_version

lazy from .album import AlbumConfig, is_album_active
lazy from .album.feedback.trace import start_run
lazy from .session import UserSession

if TYPE_CHECKING:
    from .album.progress import UserRunSnapshot


async def setup_paint(
    on_user_failed: Callable[[str], None] | None = None,
    *,
    album: AlbumConfig | None = None,
    on_progress: Callable[[UserRunSnapshot], None] | None = None,
) -> bool:
    users = UsersConfig.load().users
    selected = (
        {user.identifier for user in album.select_users(users)} if album is not None and is_album_active() else set()
    )
    if selected:
        start_run(len(selected))
    failed = False

    async def run_user(user: UserConfig) -> None:
        nonlocal failed
        with logger.contextualize(user_id=user.identifier):
            logger.info("Starting paint loop")
            try:
                album_config = album if user.identifier in selected else None
                session = UserSession(user, album_config, on_progress=on_progress)
                await session.run()
                if session.album_failed:
                    failed = True
            except Exception:
                failed = True
                logger.exception("Paint loop failed")
                if on_user_failed is not None:
                    on_user_failed(user.identifier)

    async with anyio.create_task_group() as tg:
        for index, user in enumerate(users):
            if index:
                await anyio.sleep(30)
            tg.start_soon(run_user, user)

    return not failed


async def run_painter(
    on_user_failed: Callable[[str], None] | None = None,
    *,
    album: AlbumConfig | None = None,
    on_progress: Callable[[UserRunSnapshot], None] | None = None,
) -> bool:
    logger.opt(colors=True).info(f"Starting painter loop (version=<c>{get_app_version()}</>)")
    ensure_config_ready()

    failed = False
    try:
        async with create_playwright_context():
            failed = not await setup_paint(on_user_failed, album=album, on_progress=on_progress)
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
