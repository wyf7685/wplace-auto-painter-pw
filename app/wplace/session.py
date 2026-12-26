import random
import time
from math import inf

lazy import anyio

lazy from app.exception import ShouldQuit, flatten_exception_group
lazy from app.log import logger
lazy from app.schemas import UserConfig

from .paint import Painter, Retry
lazy from .album import AlbumConfig, task
lazy from .page import UserContext


class UserSession:
    """Run one account serially. Only the scheduler owns the persistent browser profile."""

    def __init__(self, user: UserConfig, album: AlbumConfig | None = None) -> None:
        self.user = user
        self.painter = Painter(user)
        self.album = album
        self.album_failed = False

    async def run(self) -> None:
        paint_at = 0.0
        window = task.AlbumWindow(eligible_at=0, preferred_at=0, latest_at=0) if self.album else None
        while True:
            if window and not task.active():
                window = None
            if paint_at == inf and window is None:
                return

            async with UserContext.create(self.user) as context:
                first = True
                while True:
                    now = time.monotonic()
                    if paint_at <= now:
                        result = await self.painter.run_cycle(context, first_cycle=first)
                        if result == "continue":
                            if first:
                                await anyio.sleep(random.uniform(0.5, 2.5))
                                first = False
                            continue
                        first = False
                        if isinstance(result, Retry):
                            paint_at = result.retry_at
                            if result.account_wide and window is not None:
                                window = task.AlbumWindow(
                                    eligible_at=max(paint_at, window.eligible_at),
                                    preferred_at=max(paint_at, window.preferred_at),
                                    latest_at=max(paint_at, window.latest_at),
                                )
                            break
                        paint_at = inf if result == "finished" else result.wake_at
                        if window is None:
                            break
                        continue

                    # An early cycle may borrow a paint context, never open one of its own.
                    if window is None or now < (window.preferred_at if first else window.eligible_at):
                        break
                    assert self.album is not None
                    early = now < window.preferred_at
                    logger.opt(colors=True).info(
                        "Starting album cycle (reuse=<c>{}</>, early=<c>{}</>)", not first, early
                    )
                    try:
                        window = await task.run_cycle(context, self.album, combined=True, early=early)
                    except Exception as exc:
                        if any(isinstance(error, ShouldQuit) for error in flatten_exception_group(exc)):
                            raise
                        # A timed-out purchase may have committed. Drop this task and the suspect context.
                        logger.exception("Album stopped for this account; restart to read fresh server state")
                        self.album_failed = True
                        window = None
                        break
                    if paint_at > time.monotonic():
                        break

            deadline = min(paint_at, window.wake_at(paint_at)) if window else paint_at
            if deadline == inf:
                return
            await anyio.sleep(max(0.0, deadline - time.monotonic()))
