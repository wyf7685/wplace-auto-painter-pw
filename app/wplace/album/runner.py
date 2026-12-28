import time
from collections.abc import Callable
from datetime import UTC, datetime

lazy import anyio

from app.log import logger
from app.schemas import UserConfig
lazy from app.browser import create_playwright_context
lazy from app.config import UsersConfig
lazy from app.wplace.page import UserContext

from .config import AlbumConfig
from .model import END, START
from .progress import ProgressTracker, UserRunSnapshot
from .task import run_cycle
lazy from .feedback.trace import start_run

logger = logger.opt(colors=True)


async def _run_user(user: UserConfig, config: AlbumConfig, *, once: bool, progress: ProgressTracker) -> None:
    initial = True
    while datetime.now(UTC) < END:
        async with UserContext.create(user) as context:
            context.on_login = progress.confirm_identity
            window = await run_cycle(context, config, combined=False, initial=initial, once=once, progress=progress)
        initial = False
        if window is None:
            return
        progress.waiting(paint_at=None, album_window=window)
        await anyio.sleep(max(0, window.preferred_at - time.monotonic()))


async def run_album(
    config: AlbumConfig,
    *,
    once: bool,
    on_progress: Callable[[UserRunSnapshot], None] | None = None,
    on_user_failed: Callable[[str], None] | None = None,
) -> bool:
    now = datetime.now(UTC)
    if not START <= now < END:
        logger.info("Christmas Album is not active (<y>{}</> to <y>{}</>)", START, END)
        return True
    users = config.select_users(UsersConfig.load().users)
    start_run(len(users))
    failed = False

    async def run(user: UserConfig) -> None:
        nonlocal failed
        progress = ProgressTracker(user.identifier, on_progress, album=True)
        with logger.contextualize(user_id=user.identifier):
            progress.starting()
            try:
                await _run_user(user, config, once=once, progress=progress)
            except anyio.get_cancelled_exc_class():
                if datetime.now(UTC) >= END:
                    progress.finish()
                else:
                    progress.stopped()
                raise
            except Exception:
                # A timed-out write may have committed. Never replay it on this page.
                failed = True
                logger.exception("Album stopped for this account; restart to read fresh server state")
                progress.error(album=True)
                if on_user_failed is not None:
                    on_user_failed(user.identifier)
            else:
                progress.finish()

    with anyio.move_on_after((END - now).total_seconds()):
        async with create_playwright_context(), anyio.create_task_group() as group:
            for index, user in enumerate(users):
                if index:
                    await anyio.sleep(30)
                group.start_soon(run, user)
    return not failed
