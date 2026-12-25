from datetime import UTC, datetime, timedelta

lazy import anyio

from app.log import logger
from app.schemas import UserConfig
lazy from app.browser import create_playwright_context
lazy from app.config import UsersConfig
lazy from app.wplace.page import UserContext

from .config import AlbumConfig
from .model import END, START
from .purchase import next_delay
lazy from .page import AlbumPage

logger = logger.opt(colors=True)


async def _run_user(user: UserConfig, config: AlbumConfig, *, once: bool) -> None:
    while datetime.now(UTC) < END:
        # Release the persistent profile before waiting for a refill.
        async with UserContext.create(user) as context, context.new_page(close_others=False) as page:
            player = await AlbumPage(page).cycle(config)
        if player is None or once:
            return
        now = datetime.now(UTC)
        delay = next_delay(config, player, now)
        if delay is None:
            logger.info("No further album cycles before the event ends")
            return
        wake = now + timedelta(seconds=delay)
        logger.info("Next album cycle at <g>{:%Y-%m-%d %H:%M:%S}</> (in <y>{:.0f}s</>)", wake.astimezone(), delay)
        await anyio.sleep(delay)


async def run_album(config: AlbumConfig, *, once: bool) -> bool:
    now = datetime.now(UTC)
    if not START <= now < END:
        logger.info("Christmas Album is not active (<y>{}</> to <y>{}</>)", START, END)
        return True
    users = config.select_users(UsersConfig.load().users)
    failed = False

    async def run(user: UserConfig) -> None:
        nonlocal failed
        with logger.contextualize(user_id=user.identifier):
            try:
                await _run_user(user, config, once=once)
            except Exception:
                # A timed-out write may have committed. Never replay it on this page.
                failed = True
                logger.exception("Album stopped for this account; restart to read fresh server state")

    with anyio.move_on_after((END - now).total_seconds()):
        async with create_playwright_context(), anyio.create_task_group() as group:
            for index, user in enumerate(users):
                if index:
                    await anyio.sleep(30)
                group.start_soon(run, user)
    return not failed
