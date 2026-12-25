import random
import time

lazy import anyio

lazy from app.schemas import UserConfig

from .paint import Painter, Retry
lazy from .page import UserContext


class UserSession:
    """Keep account state across browser lifetimes, but never hold a browser during refill or backoff."""

    def __init__(self, user: UserConfig) -> None:
        self.user = user
        self.painter = Painter(user)

    async def run(self) -> None:
        while True:
            async with UserContext.create(self.user) as context:
                result = await self.painter.run_cycle(context, first_cycle=True)
                if result == "continue":
                    await anyio.sleep(random.uniform(0.5, 2.5))
                    while result == "continue":
                        result = await self.painter.run_cycle(context, first_cycle=False)
                if result == "finished":
                    return
                deadline = result.retry_at if isinstance(result, Retry) else result.wake_at

            # RetryableError deadlines use time.monotonic(), not the event loop's clock epoch.
            await anyio.sleep(max(0.0, deadline - time.monotonic()))
