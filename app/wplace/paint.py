import contextlib
import random
import time
from collections.abc import AsyncGenerator, Iterable
from datetime import datetime, timedelta
from typing import Literal

import anyio
from pydantic import BaseModel
lazy import httpx2
lazy from bot7685_ext.wplace import ColorEntry, group_adjacent
lazy from bot7685_ext.wplace.consts import ColorName

from app.log import logger
lazy from app.exception import (
    PaintFinished,
    PaintRequestFailed,
    RetryableError,
    ShouldQuit,
    TokenExpired,
    flatten_exception_group,
)
lazy from app.schemas import TemplateConfig, UserConfig, WplacePixelCoords, WplaceUserInfo
lazy from app.utils import Highlight

from .progress import PaintOperation, WaitReason
lazy from .credentials import is_token_expired
lazy from .page import UserContext
lazy from .paint_input import PAINT_INPUT_HANDLERS
lazy from .paint_input.common import Pixel
lazy from .purchase import process_purchase
lazy from .resolver import resolve_js
lazy from .script_data import PaintBatch
lazy from .template import calc_template_diff

logger = logger.opt(colors=True)

# Colors currently being painted across concurrent users, guarded by `COLORS_CLAIMER_LOCK`.
COLORS_CLAIMER_LOCK = anyio.Lock()
CLAIMED_COLORS: set[ColorName] = set()


def _construct_paint_batch(base: WplacePixelCoords, pixels: list[Pixel]) -> PaintBatch:
    return PaintBatch(
        location=base.offset(pixels[0].x, pixels[0].y),
        paint_args=[(*base.offset(x, y).as_dtuple(), color_id) for x, y, color_id in pixels],
    )


class Wait(BaseModel, frozen=True):
    wake_at: float
    reason: WaitReason


class Retry(BaseModel, frozen=True):
    retry_at: float


type CycleResult = Literal["continue", "finished"] | Wait | Retry


class Painter:
    def __init__(self, user: UserConfig) -> None:
        self.user = user
        self._user_info_cache: tuple[WplaceUserInfo, datetime] | None = None

    async def get_user_info(self, context: UserContext) -> WplaceUserInfo:
        if self._user_info_cache is not None:
            user_info, fetched_at = self._user_info_cache
            if datetime.now() - fetched_at < timedelta(seconds=30):
                logger.debug(f"Using cached user info: {Highlight.apply(user_info)}")
                return user_info

        user_info = await context.fetch_user_info()
        fetched_at = datetime.now()
        self._user_info_cache = (user_info, fetched_at)
        logger.debug(f"Fetched user info: {Highlight.apply(user_info)}")

        logger.info(f"Current droplets: 💧 <y>{user_info.droplets}</>")
        charges = user_info.charges
        remaining_secs = charges.remaining_secs()
        recover_time = (fetched_at + timedelta(seconds=remaining_secs)).strftime("%Y-%m-%d %H:%M:%S")
        logger.info(f"Current charge: 🎨 <y>{charges.count:.2f}</>/<y>{charges.max}</> ")
        logger.info(f"Remaining: ⏱️ <y>{remaining_secs:.2f}</>s, recovers at <g>{recover_time}</>")
        return user_info

    @contextlib.asynccontextmanager
    async def claim_painting_color(self, names: Iterable[ColorName]) -> AsyncGenerator[frozenset[ColorName]]:
        """Claim as many of `names` as are still free, yielding the ones actually held.

        Claiming never blocks: a color taken by another painter since it was
        selected is dropped rather than waited on, so a slow peer cannot stall
        this cycle. `COLORS_CLAIMER_LOCK` keeps the batch acquisition atomic.
        """
        claimed: set[ColorName] = set()
        try:
            async with COLORS_CLAIMER_LOCK:
                for name in names:
                    if name in CLAIMED_COLORS:
                        logger.debug(f"Color claimed by another painter, skipping: <g>{name}</>")
                        continue
                    logger.debug(f"Claimed color: <g>{name}</>")
                    claimed.add(name)
                CLAIMED_COLORS.update(claimed)
            yield frozenset(claimed)
        finally:
            CLAIMED_COLORS.difference_update(claimed)

    async def select_paint_color(
        self, user_info: WplaceUserInfo, limit: float
    ) -> tuple[TemplateConfig, list[ColorEntry]] | None:
        preferred = self.user.preferred_colors

        def sort_key(entry: ColorEntry) -> tuple[int, ...]:
            rank = preferred.index(entry.name) if entry.name in preferred else len(preferred) + 1
            return (-rank, entry.is_paid, entry.name in user_info.own_colors, entry.count)

        async def select(template: TemplateConfig) -> tuple[list[ColorEntry], bool]:
            diff = await calc_template_diff(template, include_pixels=True)
            entries: list[ColorEntry] = []
            blocked = False
            total = 0
            for entry in sorted(diff, key=sort_key, reverse=True):
                if entry.count <= 0 or entry.name not in user_info.own_colors:
                    continue
                if entry.name in CLAIMED_COLORS:
                    blocked = True
                    continue
                logger.info(f"Select color: <g>{entry.name}</> with <y>{entry.count}</> pixels to paint.")
                entries.append(entry)
                total += entry.count
                if total >= user_info.charges.count * 0.9 or total >= limit:
                    break
            return entries, blocked

        if self.user.selected_area is not None:
            logger.info(f"Using selected area for painting: <g>{self.user.selected_area}</>")
            cropped = self.user.template.crop(self.user.selected_area)
            entries, _ = await select(cropped)
            if entries:
                return cropped, entries
            logger.warning("No available colors to paint in the selected area, falling back to full template.")

        entries, blocked = await select(self.user.template)
        if entries:
            return self.user.template, entries
        if blocked:
            logger.info("All remaining paintable colors are held by other painters; skipping this cycle.")
            return None
        raise PaintFinished("No colors available to paint")

    async def prepare_pixels(self, entries: list[ColorEntry], charges: int) -> list[Pixel] | None:
        logger.info("Grouping pixels...")
        groups = await group_adjacent([(x, y, e.id) for e in entries for x, y in e.pixels])
        logger.info(f"Found <y>{len(groups)}</> groups of adjacent pixels to paint.")
        colors_rank = self.user.preferred_colors_rank()
        pixels = sorted((Pixel(*p) for g in groups for p in g), key=lambda p: colors_rank[p[2]])
        pixels_to_paint = min(charges, len(pixels))
        if self.user.max_paint_charges is not None:
            pixels_to_paint = min(pixels_to_paint, int(self.user.max_paint_charges * random.uniform(0.95, 1.05)))
        if pixels_to_paint <= 0:
            logger.warning("Not enough pixels to paint.")
            return None
        logger.info(f"Preparing to paint <y>{pixels_to_paint}</> pixels...")
        return pixels[:pixels_to_paint]

    async def paint_pixels(self, context: UserContext, user_info: WplaceUserInfo, limit: float) -> bool:
        progress = context.progress
        progress.operation(PaintOperation.CALCULATE_DIFF)
        resolved_js = await resolve_js()
        logger.info(f"Resolved paint functions: {Highlight.apply(resolved_js)}")

        if (selected := await self.select_paint_color(user_info, limit)) is None:
            return False
        template, entries = selected
        base = template.get_coords()[0]

        async with self.claim_painting_color(entry.name for entry in entries) as claimed:
            if not claimed:
                logger.warning("All selected colors were claimed by other painters, skipping this cycle.")
                return False

            progress.operation(PaintOperation.PREPARE_PIXELS)
            pixels = await self.prepare_pixels(
                [entry for entry in entries if entry.name in claimed],
                int(min(user_info.charges.count, limit)),
            )
            if not pixels:
                return False

            batch = _construct_paint_batch(base, pixels)
            async with context.open_user_page(batch, resolved_js) as page:
                progress.operation(PaintOperation.PAINT)
                delay = random.uniform(3, 7)
                logger.info(f"Waiting for <y>{delay:.2f}</> seconds before painting...")
                await anyio.sleep(delay)

                async with page.open_paint_panel() as paint:
                    await anyio.sleep(random.uniform(0.5, 1.5))
                    await paint.select_color(pixels[0].color)
                    await PAINT_INPUT_HANDLERS[self.user.paint_input_mode](pixels, page, paint)

                    delay = random.uniform(3, 7)
                    logger.info(f"Waiting for <y>{delay:.2f}</> seconds before submitting...")
                    await anyio.sleep(delay)
                    await paint.submit()

        return True

    async def _auto_purchase(self, context: UserContext, user_info: WplaceUserInfo) -> WplaceUserInfo:
        config = self.user.auto_purchase
        if config is None:
            return user_info

        logger.info(f"Checking auto-purchase: {Highlight.apply(config)}")
        if not await process_purchase(context, user_info):
            logger.info("No purchase made.")
            return user_info

        logger.info("Purchase completed, refetching user info...")
        self._user_info_cache = None
        return await self.get_user_info(context)

    async def _report_selected_area(self, context: UserContext) -> None:
        if self.user.selected_area is None:
            return

        context.progress.operation(PaintOperation.CALCULATE_DIFF)
        cropped = self.user.template.crop(self.user.selected_area)
        diff = await calc_template_diff(cropped, include_pixels=False)
        if top := sorted((e for e in diff if e.count), key=lambda e: e.count, reverse=True)[:5]:
            logger.info(f"Top {len(top)} colors needed in selected area:")
            for idx, entry in enumerate(top, 1):
                logger.info(f" {idx}. <g>{entry.name}</>: <y>{entry.count}</> pixels")
        else:
            logger.warning("Selected area is fully painted, consider changing it.")

    def _plan_wait(self, user_info: WplaceUserInfo, *, painted: bool, can_paint: bool) -> Wait:
        charges = user_info.charges
        minimum = self.user.min_paint_charges
        reason = WaitReason.INTERVAL
        if painted:
            wait_secs = min(
                60 * 60 * 4 + random.uniform(-10, 10) * 60,  # 4hrs +/- 10min
                charges.remaining_secs() * random.uniform(0.85, 0.95),
            )
        else:
            wait_secs = max(
                60 * 10 + random.uniform(-2, 2) * 60,  # 10min +/- 2min
                charges.secs_until(minimum),
            )
            # A purchase can lift an initially low balance above the threshold without a paint attempt.
            if can_paint:
                reason = WaitReason.BLOCKED
            elif charges.count < minimum:
                reason = WaitReason.LOW_BALANCE

        wakeup_at = datetime.now() + timedelta(seconds=wait_secs)
        logger.info(f"Sleeping for <y>{wait_secs / 60:.2f}</> minutes...")
        logger.info(f"Next paint cycle at <g>{wakeup_at:%Y-%m-%d %H:%M:%S}</>.")
        return Wait(wake_at=time.monotonic() + wait_secs, reason=reason)

    async def _run_once(self, context: UserContext, limit: float) -> Literal["continue"] | Wait:
        logger.info("Starting painting cycle...")
        logger.debug(f"User config: {Highlight.apply(self.user)}")

        if is_token_expired(self.user.credentials.token.get_secret_value()):
            logger.warning("Token expired, stopping paint loop.")
            raise TokenExpired("Token expired")

        user_info = await self.get_user_info(context)
        minimum = self.user.min_paint_charges
        can_paint = user_info.charges.count >= minimum
        painted = False
        if can_paint:
            painted = await self.paint_pixels(context, user_info, limit)
            if painted:
                self._user_info_cache = None
                user_info = await self.get_user_info(context)
            else:
                logger.warning("Nothing was painted this cycle.")
        else:
            logger.warning("Not enough charges to paint pixels.")
            logger.warning(f"Minimum required charges: <y>{minimum}</>")

        user_info = await self._auto_purchase(context, user_info)
        # Immediately retrying a cycle that never painted could busy-spin on a blocked color.
        if painted:
            if user_info.charges.count >= minimum:
                logger.info(f"Still have enough charges to paint (>=<y>{minimum}</>), continuing immediately.")
                return "continue"
            await self._report_selected_area(context)

        return self._plan_wait(user_info, painted=painted, can_paint=can_paint)

    async def run_cycle(self, context: UserContext, *, first_cycle: bool) -> CycleResult:
        # Limit only the first batch in a fresh context, where a manual challenge can stall submission.
        limit = random.uniform(5, 15) if first_cycle else float("inf")
        retry_at = 0.0
        finished = False
        try:
            return await self._run_once(context, limit)
        except* PaintFinished as exc_group:
            first_exc = next(flatten_exception_group(exc_group))
            logger.warning(f"{type(first_exc).__name__}: {first_exc}; exiting paint loop")
            finished = True
        except* ShouldQuit:
            raise
        except* RetryableError as exc_group:
            logger.exception("Recoverable error occurred")
            retry_at = max(exc.retry_at for exc in flatten_exception_group(exc_group))
        except* PaintRequestFailed:
            logger.exception("Paint request failed")
            retry_at = max(retry_at, time.monotonic() + random.uniform(5, 10) * 60)
        except* httpx2.RequestError:
            logger.exception("Request error occurred; maybe network issue")
            retry_at = max(retry_at, time.monotonic() + random.uniform(0.5, 1.5) * 60)
        except* Exception:
            logger.exception("An error occurred")
            retry_at = max(retry_at, time.monotonic() + random.uniform(1, 3) * 60)

        if finished:
            return "finished"
        # A lost purchase response may still have changed the balance. Recompute from a fresh /me on retry.
        self._user_info_cache = None
        now = time.monotonic()
        retry_at = max(now + 1, retry_at)
        logger.warning(f"Sleeping for <y>{(retry_at - now) / 60:.2f}</> minutes before retrying...")
        return Retry(retry_at=retry_at)
