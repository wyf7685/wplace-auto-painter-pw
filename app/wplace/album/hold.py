from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from time import monotonic
from typing import TYPE_CHECKING
lazy import asyncio

import anyio
lazy from playwright.async_api import Request, Response

from app.const import assets
from app.log import logger

lazy from .feedback.trace import current, milliseconds

if TYPE_CHECKING:
    from playwright.async_api import JSHandle, Locator, Page

_HOUSE_LOCK = anyio.Lock()
_MAX_RECOVERIES = 3


class HouseHold:
    def __init__(self, page: Page, house: Locator, monitor: JSHandle, url: str) -> None:
        self.page = page
        self.house = house
        self.monitor = monitor
        self.url = url
        self.pending: set[Request] = set()
        self.responses: asyncio.Queue[Response | None] = asyncio.Queue()
        self.pressed = False
        self.recoveries = 0
        self.last_progress = 0.0
        self.timings: dict[Request, float] | None = {} if current() else None
        self.latency_ms: int | None = None
        self.interrupted_at: float | None = None

    def requested(self, request: Request) -> None:
        if request.url == self.url and request.method == "POST":
            self.pending.add(request)
            if self.timings is not None:
                self.timings[request] = monotonic()

    def failed(self, request: Request) -> None:
        if request in self.pending:
            self.responses.put_nowait(None)

    def received(self, response: Response) -> None:
        if response.request in self.pending:
            if self.timings is not None:
                self.timings[response.request] = milliseconds(self.timings[response.request])
            self.responses.put_nowait(response)

    async def press(self) -> None:
        await self.house.hover()
        if self.pending:
            return
        self.pressed = True
        await self.page.mouse.down()
        self.last_progress = anyio.current_time()

    async def release(self) -> None:
        if self.pressed:
            with anyio.CancelScope(shield=True):
                await self.page.mouse.up()
                self.pressed = False

    async def status(self) -> str:
        with anyio.fail_after(15):
            return await self.monitor.evaluate("monitor => monitor.status()")

    async def next_batch(self, *, fever: bool, fever_only: bool) -> Response | None:
        # Taps are flushed every two seconds. A lost repeat timer and a slow POST
        # need different handling: never press again while a write is unconfirmed.
        stall = 3 if fever else 4
        while self.responses.empty():
            reason = await self.status()
            if reason == "empty":
                await self.release()
                if fever_only and not self.pending:
                    # Expiry may race the press. Allow a final two-second flush
                    # before concluding that the site accepted no taps.
                    deadline = anyio.current_time() + stall
                    while not self.pending:
                        if anyio.current_time() >= deadline:
                            return None
                        await anyio.sleep(0.2)
                break
            if not self.pressed and not reason:
                reason = "released"
            if not reason and anyio.current_time() - self.last_progress >= stall:
                if self.pending:
                    break
                reason = "no click progress"
            if reason:
                if (trace := current()) and self.interrupted_at is None:
                    self.interrupted_at = monotonic()
                    trace.emit("hold_interrupted", reason=reason, pending=len(self.pending), state=trace.last)
                await self.release()
                if self.pending:
                    break
                if self.recoveries >= _MAX_RECOVERIES:
                    if trace:
                        trace.error = "hold_recovery_exhausted"
                    raise RuntimeError(f"House hold interrupted after {self.recoveries} recoveries: {reason}")
                self.recoveries += 1
                logger.warning("House hold interrupted ({}); resuming {}/{}", reason, self.recoveries, _MAX_RECOVERIES)
                await self.press()
            await anyio.sleep(0.2)
        return await self.receive_batch()

    async def receive_batch(self) -> Response:
        with anyio.fail_after(15):
            response = await self.responses.get()
        if response is None:
            if trace := current():
                trace.error = "network_error"
            raise RuntimeError("Unconfirmed house clicks; check the account before retrying")
        self.pending.remove(response.request)
        if self.timings is not None:
            self.latency_ms = int(self.timings.pop(response.request))
        return response

    def confirm_progress(self) -> None:
        if self.recoveries and self.interrupted_at is not None:
            if trace := current():
                trace.emit("hold_recovered", attempts=self.recoveries, duration_ms=milliseconds(self.interrupted_at))
            self.interrupted_at = None
        self.recoveries = 0
        self.last_progress = anyio.current_time()


@asynccontextmanager
async def hold_house(page: Page, house: Locator, url: str) -> AsyncGenerator[HouseHold]:
    async with _HOUSE_LOCK:
        monitor = await house.evaluate_handle(assets.album_hold())
        hold = HouseHold(page, house, monitor, url)
        page.on("request", hold.requested)
        page.on("requestfailed", hold.failed)
        page.on("response", hold.received)
        try:
            yield hold
        finally:
            page.remove_listener("request", hold.requested)
            page.remove_listener("requestfailed", hold.failed)
            page.remove_listener("response", hold.received)
            with anyio.CancelScope(shield=True):
                try:
                    await hold.release()
                finally:
                    try:
                        if not page.is_closed():
                            await monitor.evaluate("monitor => monitor.dispose()")
                    finally:
                        await monitor.dispose()
