import random
import time
from collections.abc import Callable
from math import inf
from typing import TYPE_CHECKING

lazy import anyio

lazy from app.exception import ShouldQuit, flatten_exception_group
lazy from app.log import logger
lazy from app.schemas import UserConfig

from .paint import Painter, Retry
lazy from .album import AlbumConfig, task
lazy from .album.progress import ProgressTracker
lazy from .page import UserContext

if TYPE_CHECKING:
    from .album.progress import UserRunSnapshot


class UserSession:
    """Run one account serially. Only the scheduler owns the persistent browser profile."""

    def __init__(
        self,
        user: UserConfig,
        album: AlbumConfig | None = None,
        *,
        on_progress: Callable[[UserRunSnapshot], None] | None = None,
    ) -> None:
        self.user = user
        self.painter = Painter(user)
        self.album = album
        self.album_failed = False
        self._on_progress = on_progress

    async def _run(self, tracker: ProgressTracker) -> None:
        paint_at = 0.0
        paint_retry = False
        initial_window = task.AlbumWindow(eligible_at=0, preferred_at=0, latest_at=0) if self.album else None
        window = initial_window
        initial_album = True
        while True:
            if window and not task.active():
                window = None
                tracker.album_ended()
            if paint_at == inf and window is None:
                return

            async with UserContext.create(self.user) as context:
                context.on_login = tracker.confirm_identity
                first = True
                while True:
                    now = time.monotonic()
                    if paint_at <= now:
                        paint_retry = False
                        tracker.begin_paint()
                        result = await self.painter.run_cycle(context, first_cycle=first)
                        if result == "continue":
                            if first:
                                delay = random.uniform(0.5, 2.5)
                                tracker.waiting(
                                    paint_at=time.monotonic() + delay,
                                    album_window=None if window is initial_window else window,
                                    paint_retry=False,
                                )
                                await anyio.sleep(delay)
                                first = False
                            continue
                        first = False
                        if isinstance(result, Retry):
                            paint_retry = True
                            paint_at = result.retry_at
                            tracker.set_paint_at(paint_at)
                            if result.account_wide and window is not None:
                                window = task.AlbumWindow(
                                    eligible_at=max(paint_at, window.eligible_at),
                                    preferred_at=max(paint_at, window.preferred_at),
                                    latest_at=max(paint_at, window.latest_at),
                                )
                                tracker.set_album_window(window)
                            break
                        paint_at = inf if result == "finished" else result.wake_at
                        tracker.set_paint_at(None if paint_at == inf else paint_at)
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
                        window = await task.run_cycle(
                            context, self.album, combined=True, initial=initial_album, early=early, progress=tracker
                        )
                        initial_album = False
                    except Exception as exc:
                        if any(isinstance(error, ShouldQuit) for error in flatten_exception_group(exc)):
                            tracker.error(album=True)
                            raise
                        # A timed-out purchase may have committed. Drop this task and the suspect context.
                        logger.exception("Album stopped for this account; restart to read fresh server state")
                        self.album_failed = True
                        tracker.isolated_album_error()
                        window = None
                        break
                    if window is None:
                        tracker.album_ended()
                    else:
                        tracker.set_album_window(window)
                    if paint_at > time.monotonic():
                        break

            deadline = min(paint_at, window.wake_at(paint_at)) if window else paint_at
            if deadline == inf:
                return
            now = time.monotonic()
            if deadline > now:
                tracker.waiting(
                    paint_at=None if paint_at == inf else paint_at,
                    album_window=window,
                    paint_retry=paint_retry,
                )
            await anyio.sleep(max(0.0, deadline - now))

    async def run(self) -> None:
        tracker = ProgressTracker(self.user.identifier, self._on_progress, album=self.album is not None)
        tracker.starting()
        try:
            await self._run(tracker)
        except anyio.get_cancelled_exc_class():
            tracker.stopped()
            raise
        except Exception:
            tracker.error()
            raise
        else:
            if self.album_failed:
                tracker.error(album=True)
            else:
                tracker.finish()
