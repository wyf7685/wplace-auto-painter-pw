import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, model_validator
lazy import anyio

from app.log import logger

from .config import AlbumConfig
from .model import END, START, AlbumResponse
from .purchase import FINAL_ROUND, next_delay, threshold
lazy from .feedback.trace import trace_cycle
lazy from .page import AlbumPage

if TYPE_CHECKING:
    from ..page import UserContext
    from .progress import ProgressTracker


class AlbumWindow(BaseModel, frozen=True):
    eligible_at: float = Field(allow_inf_nan=False)
    preferred_at: float = Field(allow_inf_nan=False)
    latest_at: float = Field(allow_inf_nan=False)

    @model_validator(mode="after")
    def check_order(self) -> AlbumWindow:
        if not self.eligible_at <= self.preferred_at <= self.latest_at:
            raise ValueError("Album window times must be monotonic")
        return self

    def wake_at(self, paint_at: float) -> float:
        if self.preferred_at <= paint_at <= self.latest_at:
            return paint_at
        return self.preferred_at


def active() -> bool:
    return START <= datetime.now(UTC) < END


def refill_window(config: AlbumConfig, state: AlbumResponse, now: float) -> AlbumWindow | None:
    player = state.me
    if player is None or state.time >= FINAL_ROUND:
        return None
    final = now + (FINAL_ROUND - state.time).total_seconds()
    interval = player.recharge_seconds
    elapsed = max(0, state.now - player.charge_at) / 1000 if player.charge_at else 0

    def deadline(target: int) -> float:
        if target <= player.energy:
            return now
        return min(final, now + max(1, (target - player.energy) * interval - elapsed))

    return AlbumWindow(
        eligible_at=deadline(threshold(config, player, early=True)),
        preferred_at=deadline(threshold(config, player, early=False)),
        latest_at=deadline(player.capacity - 5),
    )


async def run_cycle(
    context: UserContext,
    config: AlbumConfig,
    *,
    combined: bool,
    initial: bool,
    early: bool = False,
    once: bool = False,
    progress: ProgressTracker | None = None,
) -> AlbumWindow | None:
    now = datetime.now(UTC)
    if not START <= now < END:
        return None
    if progress is not None:
        progress.begin_album()
    with anyio.move_on_after((END - now).total_seconds()):
        with trace_cycle(config, initial=initial, early=early) as trace:
            async with context.new_page(close_others=False) as page:
                state = await AlbumPage(page, progress=progress, context=context).cycle(
                    config, combined=combined, initial=initial, early=early
                )
            if progress is not None:
                # Page cleanup may have shielded a pending cancellation.
                await anyio.lowlevel.checkpoint_if_cancelled()
                progress.complete_album_cycle()
            if trace:
                trace.action = "schedule"
            if once or state.me is None:
                if trace:
                    trace.emit("scheduled", reason="not_joined" if state.me is None else "once")
                return None
            clock = time.monotonic()
            if combined:
                window = refill_window(config, state, clock)
            else:
                delay = next_delay(config, state.me, state.time)
                if delay is None:
                    if trace:
                        trace.emit("scheduled", reason="event_end")
                    return None
                wake = clock + delay
                window = AlbumWindow(eligible_at=wake, preferred_at=wake, latest_at=wake)
            if window is not None:
                delay = window.preferred_at - clock
                wake_time = datetime.now(UTC) + timedelta(seconds=delay)
                logger.opt(colors=True).info(
                    "Next album target at <g>{:%Y-%m-%d %H:%M:%S}</> (in <y>{:.0f}s</>)", wake_time.astimezone(), delay
                )
            if trace:
                if window is None:
                    trace.emit("scheduled", reason="event_end")
                else:
                    trace.emit(
                        "scheduled",
                        reason="combined" if combined else "refill",
                        delay_seconds=round(window.preferred_at - clock),
                        eligible_seconds=round(window.eligible_at - clock),
                        latest_seconds=round(window.latest_at - clock),
                    )
            return window
    return None
