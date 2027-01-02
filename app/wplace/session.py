import random
import time

lazy import anyio

lazy from app.schemas import UserConfig

from .paint import Painter, Retry
lazy from .page import UserContext
lazy from .progress import PaintPhase, PaintProgress, ProgressCallback, WaitReason


class UserSession:
    """Keep account state across browser lifetimes, but never hold a browser during refill or backoff."""

    def __init__(self, user: UserConfig, *, on_progress: ProgressCallback | None = None) -> None:
        self.user = user
        self.painter = Painter(user)
        self.progress = PaintProgress(user, on_progress) if on_progress is not None else None

    async def run(self) -> None:
        try:
            await self._run_loop()
        except anyio.get_cancelled_exc_class():
            if self.progress is not None:
                self.progress.publish(PaintPhase.STOPPED)
            raise
        except Exception:
            if self.progress is not None:
                self.progress.publish(PaintPhase.FAILED)
            raise
        else:
            if self.progress is not None:
                self.progress.publish(PaintPhase.FINISHED)

    async def _run_loop(self) -> None:
        while True:
            if self.progress is not None:
                self.progress.publish(PaintPhase.STARTING)
            async with UserContext.create(self.user, progress=self.progress) as context:
                result = await self.painter.run_cycle(context, first_cycle=True)
                if result == "continue":
                    delay = random.uniform(0.5, 2.5)
                    if self.progress is not None:
                        self.progress.waiting(WaitReason.INTERVAL, time.monotonic() + delay)
                    await anyio.sleep(delay)
                    while result == "continue":
                        result = await self.painter.run_cycle(context, first_cycle=False)
                if result == "finished":
                    return
                deadline = result.retry_at if isinstance(result, Retry) else result.wake_at

            if self.progress is not None:
                self.progress.waiting(WaitReason.RETRY if isinstance(result, Retry) else result.reason, deadline)
            # RetryableError deadlines use time.monotonic(), not the event loop's clock epoch.
            await anyio.sleep(max(0.0, deadline - time.monotonic()))
