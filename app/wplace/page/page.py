import contextlib
import itertools
import json
import math
import random
import re
import time
import uuid
from collections.abc import AsyncGenerator, Sequence
from typing import Literal, Self
lazy import asyncio

lazy import anyio
lazy from playwright.async_api import ConsoleMessage, Error, Locator, Page, Request, Response

lazy from app import assets
lazy from app.browser import pw_timeout_error
lazy from app.const import APP_NAME_HUMAN_READABLE
lazy from app.exception import (
    ElementNotFound,
    PaintAccountBanned,
    PaintRequestBlocked,
    PaintRequestFailed,
    RetryableError,
    ShouldQuit,
    TokenExpired,
)
lazy from app.i18n import tr
lazy from app.log import escape_tag
lazy from app.utils import toast

lazy from ..progress import PaintOperation
lazy from ..script_data import PaintBatch, ResolvedJs
lazy from .context import UserContext
lazy from .panel import PaintPanel

PAINT_OPEN_SELECTOR = ".disable-pinch-zoom > div.absolute button:has(> .paint-button-content):not(.paint-panel *)"
PAINT_REQUEST_URL = "https://backend.wplace.live/paint"

# Both initial navigation and subsequent camera jumps use the same projection.
CANVAS_ZOOM = 15

# CSS pixels covered by one canvas pixel at `CANVAS_ZOOM`, measured against the
# live site. Only valid for `CANVAS_ZOOM`: every mouse offset below is scaled by
# it, so a stale value silently paints at the wrong coordinates. Re-measure if
# `CANVAS_ZOOM` changes or wplace alters its map projection.
CANVAS_PX_PER_PIXEL = 8.192


def _captcha_provider(url: str) -> str | None:
    if url.startswith("https://challenges.cloudflare.com/"):
        return "Turnstile"
    if re.match(r"https://(?:[a-z0-9-]+\.)*hcaptcha\.com/", url):
        return "hCaptcha"
    return None


class WplacePage:
    """One batch's controls and response state on a context-owned browser page."""

    page: Page
    _target_count: int

    def __init__(self, context: UserContext) -> None:
        self.log = context.log
        self._progress = context.progress
        self._channel_id = uuid.uuid4().hex[:8]
        self._console_prefix = f"{self._channel_id} "
        self.has_captcha = False
        self.challenge_finished = anyio.Event()
        self._challenge_started: float | None = None
        self._unknown_challenge_errors: dict[str, int] = {}
        self._paint_response_tasks: set[asyncio.Task[None]] = set()
        self._paint_error: Exception | None = None
        self.document_lost = False
        self._submit_started = False
        # Set only after the injected script completes the whole batch.
        self._submit_succeeded = False
        self.reusable = False

    @property
    def submit_bridge_selector(self) -> str:
        return f"#bridge-{self._channel_id}"

    @classmethod
    @contextlib.asynccontextmanager
    async def create(
        cls,
        context: UserContext,
        page: Page,
        batch: PaintBatch,
        resolved_js: ResolvedJs,
        *,
        reuse: bool,
    ) -> AsyncGenerator[Self]:
        self = cls(context)
        self.page = page
        self._target_count = len(batch.paint_args)
        self.log.debug(f"Using submit bridge: <c>{self.submit_bridge_selector}</>")
        if not reuse:
            self.log.info(
                f"WPlace Version: <y>{escape_tag(resolved_js.patch_version)}</> "
                f"(build <y>{escape_tag(resolved_js.build_version or 'unknown')}</>)"
            )
            await page.goto(
                batch.location.to_share_url(zoom=CANVAS_ZOOM), timeout=60_000, wait_until="domcontentloaded"
            )

        # Closing the tab or browser destroys the bridge just like a reload, even during a manual challenge.
        page.on("close", self._on_document_lost)
        page.on("domcontentloaded", self._on_document_lost)
        page.on("console", self._on_console_log)
        page.on("response", self._on_response)
        page.on("requestfailed", self._on_request_failed)
        page.on("pageerror", self._on_page_error)
        try:
            await self._prepare_batch(batch, resolved_js, reuse=reuse)
            yield self
        except ElementNotFound, Error:
            # Document loss can interrupt an in-flight locator operation.
            self.check_document()
            raise
        finally:
            page.remove_listener("close", self._on_document_lost)
            page.remove_listener("domcontentloaded", self._on_document_lost)
            page.remove_listener("console", self._on_console_log)
            page.remove_listener("response", self._on_response)
            page.remove_listener("requestfailed", self._on_request_failed)
            page.remove_listener("pageerror", self._on_page_error)
            with anyio.CancelScope(shield=True):
                await self.wait_for_paint_responses()
            self._finish_challenge("batch ended")
        self.raise_for_paint_error()
        self.ensure_submit_succeeded()

    async def _prepare_batch(self, batch: PaintBatch, resolved_js: ResolvedJs, *, reuse: bool) -> None:
        location = batch.location
        modules = resolved_js.modules
        await self.find_paint_open_button()
        if not reuse:
            # The opener can precede locale initialization, but the map module reads translations on import.
            try:
                await self.wait_for_control(".maplibregl-canvas", "attached", timeout_ms=30_000)
            except pw_timeout_error() as exc:
                raise ElementNotFound("Map canvas did not attach before initial positioning") from exc
        lat, lng = location.to_lat_lon()
        with anyio.fail_after(30):
            await self.page.evaluate(
                assets.position_map(),
                {
                    "mapState": modules.map_state.model_dump(by_alias=True),
                    "location": {"lat": lat, "lng": lng, "zoom": CANVAS_ZOOM},
                    "jump": reuse,
                    "timeoutMs": 25_000,
                },
            )
        await self.page.evaluate(
            assets.submit_bridge(),
            {
                "channelId": self._channel_id,
                "paintArgs": batch.paint_args,
                "modules": modules.submit.model_dump(by_alias=True),
            },
        )

    def _on_document_lost(self, page: Page) -> None:
        self.document_lost = True
        self.reusable = False
        self._finish_challenge("page closed" if page.is_closed() else "page reloaded")

    def check_document(self) -> None:
        if not self.document_lost or self._submit_succeeded:
            return
        self.raise_for_paint_error()
        reason = "closed" if self.page.is_closed() else "reloaded"
        if self._submit_started:
            raise ShouldQuit(f"Paint page {reason} during submission; result unknown, stopping to avoid replay")
        raise RetryableError(f"Paint page {reason} before submission", retry_at=time.monotonic() + 1)

    async def trigger_submit(self, bridge: Locator) -> None:
        self.check_document()
        # The panel may remount between color selection and submission.
        try:
            handle = await bridge.element_handle(timeout=10_000)
        except pw_timeout_error() as exc:
            raise ElementNotFound("Submit bridge not found before submission") from exc
        try:
            self.check_document()
            self._submit_started = True
            if self._progress is not None:
                self._progress.dispatch(PaintOperation.SUBMIT)
            await handle.evaluate("(element) => element.runSubmit()")
        finally:
            await handle.dispose()

    def _start_challenge(self, response: Response, kind: str) -> None:
        ray = response.headers.get("cf-ray", "")
        if not re.fullmatch(r"[0-9a-fA-F]{16}(?:-[A-Z]{3})?", ray):
            ray = "unknown"
        self.log.warning(f"Paint challenge: {kind}, HTTP {response.status}, cf-ray={ray}")

        # Responses can repeat or finish parsing after the submit result has arrived.
        if self.has_captcha or self.challenge_finished.is_set():
            return
        self._challenge_started = time.monotonic()
        self.has_captcha = True
        if self._progress is not None:
            self._progress.operation(PaintOperation.VERIFY)
        self.log.warning("Captcha detected after triggering submit, manual intervention is required")
        toast.notify(
            APP_NAME_HUMAN_READABLE,
            tr("notification.captcha.body"),
            duration=toast.Duration.Long,
        )

    def _finish_challenge(self, outcome: str) -> None:
        if self._unknown_challenge_errors:
            counts = ", ".join(f"{source}={count}" for source, count in self._unknown_challenge_errors.items())
            self.log.warning(f"Paint challenge code=unknown: {counts}")
            self._unknown_challenge_errors.clear()
        if self._challenge_started is not None:
            elapsed = time.monotonic() - self._challenge_started
            self._challenge_started = None
            self.log.debug(f"Paint challenge ended: {outcome}, elapsed={elapsed:.2f}s")
        self.challenge_finished.set()

    def _on_request_failed(self, request: Request) -> None:
        if provider := _captcha_provider(request.url):
            reason = request.failure or ""
            if not re.fullmatch(r"net::ERR_[A-Z_]{1,60}", reason):
                reason = "unknown"
            self.log.warning(f"{provider} resource failed: {reason}")

    def _on_page_error(self, error: Error) -> None:
        if self._challenge_started is not None:
            self._log_challenge_error("pageerror", error.message)

    def _log_challenge_error(self, source: str, text: str) -> None:
        # Browser messages may contain credentials, challenge tokens or full URLs.
        match = re.search(r"\berror(?: code)?[: ]+([0-9]{6})\b", text, re.IGNORECASE)
        if match:
            self.log.warning(f"Paint challenge {source}: code={match[1]}")
        else:
            counts = self._unknown_challenge_errors
            counts[source] = counts.get(source, 0) + 1

    def _on_console_log(self, msg: ConsoleMessage) -> None:
        text = msg.text
        if not text.startswith(self._console_prefix):
            if msg.type in {"warning", "error"}:
                provider = _captcha_provider(msg.location.get("url", ""))
                if provider or self._challenge_started is not None:
                    self._log_challenge_error(f"{provider or 'page'} console {msg.type}", text)
            return

        topic, _, message = text.removeprefix(self._console_prefix).partition(" ")
        message = re.sub(r"[\x00-\x1f\x7f]+", " ", message).strip()[:500]
        match topic:
            case "submit-success":
                self.log.success(f"Paint submit <g>success</>, charges recovered: <g>{escape_tag(message)}</>")
                confirmed = self._submit_started and not self._submit_succeeded
                self._submit_succeeded = True
                self.has_captcha = False
                self._finish_challenge("submit succeeded")
                if confirmed and self._progress is not None:
                    self._progress.submitted(self._target_count)
            case "submit-error":
                if self.has_captcha and message != "Error: Challenge verification not completed":
                    message = "Submission failed during challenge"
                self.log.error(f"Paint submit <r>error</>: <r>{escape_tag(message)}</>")
                if self._paint_error is None:
                    self._record_paint_error(PaintRequestFailed(message))

    def _on_response(self, response: Response) -> None:
        if response.url != PAINT_REQUEST_URL or response.request.method != "POST":
            if response.status >= 400 and (provider := _captcha_provider(response.url)):
                self.log.warning(f"{provider} resource failed: HTTP {response.status}")
            return

        task = asyncio.create_task(self._read_paint_response(response))
        self._paint_response_tasks.add(task)

    def _log_paint_response(self, response: Response, characters: int | None = None) -> None:
        detail = f", {characters} characters" if characters is not None else ""
        self.log.debug(f"Paint response: HTTP {response.status}{detail}")

    async def _read_paint_response(self, response: Response) -> None:
        if response.ok:
            # A batch may issue multiple requests; submit-success is the batch-level signal.
            self._log_paint_response(response)
            return

        headers = response.headers
        if response.status == 401 or headers.get("x-block-reason") or headers.get("cf-mitigated"):
            self._log_paint_response(response)
            self._handle_paint_response(response, {})
            return

        try:
            with anyio.fail_after(10):
                text = await response.text()
        except TimeoutError:
            self._log_paint_response(response)
            self._record_paint_error(
                PaintRequestFailed(
                    f"Timed out reading paint response body (HTTP {response.status})",
                    status=response.status,
                )
            )
            return
        except Exception:
            self._log_paint_response(response)
            self.log.exception("Failed to read paint response")
            return

        data: object = text
        with contextlib.suppress(json.JSONDecodeError):
            data = json.loads(text)
        self._log_paint_response(response, len(text))
        self._handle_paint_response(response, data)

    def _handle_paint_response(self, response: Response, data: object) -> None:
        if self._submit_succeeded:
            return
        headers = response.headers
        block_reason = headers.get("x-block-reason", "").lower()
        if block_reason in {"integrity", "tor"}:
            self._record_paint_error(PaintRequestBlocked(f"Paint request blocked by server policy: {block_reason}"))
            return

        if response.status == 401:
            self._record_paint_error(TokenExpired("Authentication token expired during paint submit"))
            return

        if headers.get("cf-mitigated", "").lower() == "challenge" or (isinstance(data, str) and "html" in data.lower()):
            kind = "Cloudflare" if headers.get("cf-mitigated", "").lower() == "challenge" else "suspected (HTML)"
            self._start_challenge(response, kind)
            return

        payload: dict[str, object] = data if isinstance(data, dict) else {}
        code = payload.get("error")
        if code == "challenge-required":
            tier = payload.get("tier")
            level = tier if type(tier) is int and 1 <= tier <= 4 else "unknown"
            self._start_challenge(response, f"WPlace tier={level}")
            return
        if code == "verification-required":
            self.log.warning("Additional fingerprint verification required during paint submit")
            return
        if code == "timeout":
            duration_ms = payload.get("durationMs")
            suffix = f" (durationMs={duration_ms})" if isinstance(duration_ms, int | float) else ""
            self._record_paint_error(
                PaintAccountBanned(f"Paint request returned timeout; treating account as banned{suffix}")
            )
            return

        if isinstance(code, str):
            error = PaintRequestFailed(
                f"Paint request failed: {code}",
                status=response.status,
                code=code,
            )
        else:
            error = PaintRequestFailed(
                f"Paint request failed with HTTP {response.status}",
                status=response.status,
            )
        self._record_paint_error(error)

    def _record_paint_error(self, error: Exception) -> None:
        self._paint_error = error
        self._finish_challenge("submit failed")

    async def wait_for_paint_responses(self) -> None:
        while self._paint_response_tasks:
            tasks = tuple(self._paint_response_tasks)
            await asyncio.gather(*tasks)
            self._paint_response_tasks.difference_update(tasks)

    def raise_for_paint_error(self) -> None:
        if self._paint_error is not None:
            raise self._paint_error

    def ensure_submit_succeeded(self) -> None:
        if not self._submit_succeeded:
            self.check_document()
            raise PaintRequestFailed("Paint submit did not report success")

    async def wait_for_control(
        self, selector: str, state: Literal["attached", "visible"], *, timeout_ms: int = 10_000
    ) -> None:
        # Playwright Python 1.55's Locator.wait_for discards the handle from positive waits without disposing it.
        handle = await self.page.wait_for_selector(selector, strict=True, state=state, timeout=timeout_ms)
        if handle is not None:
            await handle.dispose()

    async def find_paint_open_button(self) -> Locator:
        try:
            await self.wait_for_control(PAINT_OPEN_SELECTOR, "visible")
        except pw_timeout_error() as exc:
            raise ElementNotFound("No visible paint opener found on the page") from exc
        return self.page.locator(PAINT_OPEN_SELECTOR)

    async def find_and_close_modal(self) -> None:
        modal = self.page.locator(".modal[open]")
        if await modal.count():
            self.log.info("Found modal dialog")
            close_btn = modal.locator('button[aria-label="Close"]')
            if await close_btn.count():
                await close_btn.click()
                self.log.info("Closed modal dialog")
                return
            self.log.warning("No Close button found in modal dialog")

    @contextlib.asynccontextmanager
    async def open_paint_panel(self) -> AsyncGenerator[PaintPanel]:
        self.check_document()
        await self.find_and_close_modal()
        async with PaintPanel(self) as panel:
            yield panel

    @property
    def current_page_viewport(self) -> tuple[int, int]:
        viewport = self.page.viewport_size
        if viewport is None:
            raise RuntimeError("Viewport size is not available")
        return viewport["width"], viewport["height"]

    @property
    def current_center_px(self) -> tuple[int, int]:
        w, h = self.current_page_viewport
        return w // 2, h // 2

    async def _move_by_pixel(self, dx: int, dy: int) -> None:
        """Move the page by pixel offsets."""
        if dx == 0 and dy == 0:
            await anyio.sleep(random.uniform(0.01, 0.03))
            return

        center_x, center_y = self.current_center_px
        start_x = center_x + random.uniform(-2.5, 2.5)
        start_y = center_y + random.uniform(-2.5, 2.5)
        # Randomize the path, not the requested displacement.
        target_x = start_x - dx * CANVAS_PX_PER_PIXEL
        target_y = start_y - dy * CANVAS_PX_PER_PIXEL
        vec_x = target_x - start_x
        vec_y = target_y - start_y
        distance = math.hypot(vec_x, vec_y)

        if distance < 1:
            return

        dir_x = vec_x / distance
        dir_y = vec_y / distance
        normal_x = -dir_y
        normal_y = dir_x

        await self.page.mouse.up(button="left")
        await self.page.mouse.move(start_x, start_y, steps=random.randint(3, 7))
        await anyio.sleep(random.uniform(0.02, 0.08))
        try:
            await self.page.mouse.down(button="left")
            await anyio.sleep(random.uniform(0.02, 0.07))

            arc_amplitude = random.uniform(0.6, 2.8)
            if distance > 120:
                arc_amplitude += random.uniform(0.4, 1.6)
            if random.random() < 0.45:
                arc_amplitude *= -1

            steps = max(8, min(40, int(distance / random.uniform(16.0, 24.0))))
            for idx in range(1, steps + 1):
                progress = idx / steps
                # Ease-in/out to avoid perfectly constant velocity.
                eased = 0.5 - 0.5 * math.cos(progress * math.pi)
                curve = math.sin(progress * math.pi) * arc_amplitude
                jitter_scale = 1 - abs(0.5 - progress) * 1.8
                jitter_x = random.uniform(-0.6, 0.6) * max(0.0, jitter_scale)
                jitter_y = random.uniform(-0.6, 0.6) * max(0.0, jitter_scale)

                point_x = start_x + vec_x * eased + normal_x * curve + jitter_x
                point_y = start_y + vec_y * eased + normal_y * curve + jitter_y
                await self.page.mouse.move(point_x, point_y)

                if idx < steps and random.random() < 0.12:
                    await anyio.sleep(random.uniform(0.004, 0.018))

            if random.random() < 0.35:
                await self.page.mouse.move(
                    target_x + random.uniform(-1.0, 1.0),
                    target_y + random.uniform(-1.0, 1.0),
                    steps=random.randint(2, 4),
                )
                await anyio.sleep(random.uniform(0.01, 0.04))
            await self.page.mouse.move(target_x, target_y, steps=random.randint(2, 4))

            # MapLibre samples rendered movement over 160 ms. Flush pending frames
            # before holding still so releasing the button cannot start a fling.
            await self.page.evaluate(
                "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
            )
            await anyio.sleep(random.uniform(0.2, 0.25))
        finally:
            with anyio.CancelScope(shield=True):
                await self.page.mouse.up(button="left")
        await anyio.sleep(random.uniform(0.05, 0.16))

    async def move_by_pixel(self, dx: int, dy: int, max_step: int = 30) -> None:
        if max_step <= 0:
            raise ValueError("max_step must be greater than 0")

        remaining_x, remaining_y = dx, dy
        while remaining_x or remaining_y:
            if abs(remaining_x) <= max_step and abs(remaining_y) <= max_step:
                step_x, step_y = remaining_x, remaining_y
            else:
                ratio = random.uniform(0.45, 0.8)
                step_x = round(max(-max_step, min(max_step, remaining_x * ratio)))
                step_y = round(max(-max_step, min(max_step, remaining_y * ratio)))

                if step_x == 0 and remaining_x != 0:
                    step_x = 1 if remaining_x > 0 else -1
                if step_y == 0 and remaining_y != 0:
                    step_y = 1 if remaining_y > 0 else -1

            await self._move_by_pixel(step_x, step_y)
            remaining_x -= step_x
            remaining_y -= step_y

            if remaining_x or remaining_y:
                await anyio.sleep(random.uniform(0.03, 0.12))
                if random.random() < 0.12:
                    await anyio.sleep(random.uniform(0.08, 0.25))

    async def paint_space_drag(self, offsets: Sequence[tuple[int, int]]) -> None:
        """Queue a continuous pixel stroke by holding Space while moving the pointer."""
        if not offsets:
            raise ValueError("offsets cannot be empty")
        for previous, current in itertools.pairwise(offsets):
            if max(abs(current[0] - previous[0]), abs(current[1] - previous[1])) > 1:
                raise ValueError("space drag offsets must be adjacent")

        center_x, center_y = self.current_center_px

        def screen_position(offset: tuple[int, int]) -> tuple[float, float]:
            return (
                center_x + offset[0] * CANVAS_PX_PER_PIXEL,
                center_y + offset[1] * CANVAS_PX_PER_PIXEL,
            )

        first_x, first_y = screen_position(offsets[0])
        await self.page.mouse.up(button="left")
        await self.page.mouse.move(first_x, first_y, steps=random.randint(3, 7))
        await anyio.sleep(random.uniform(0.02, 0.08))
        try:
            await self.page.keyboard.down("Space")
            for offset in offsets[1:]:
                target_x, target_y = screen_position(offset)
                await self.page.mouse.move(target_x, target_y, steps=random.randint(2, 4))
                await anyio.sleep(random.uniform(0.01, 0.04))
        finally:
            with anyio.CancelScope(shield=True):
                await self.page.keyboard.up("Space")
        await anyio.sleep(random.uniform(0.03, 0.12))

    async def click_current_pixel(self) -> None:
        """Click the current pixel on the page."""
        center_x, center_y = self.current_center_px
        target_x = center_x + random.uniform(-0.6, 0.6)
        target_y = center_y + random.uniform(-0.6, 0.6)
        approach_x = target_x + random.uniform(-6.0, 6.0)
        approach_y = target_y + random.uniform(-6.0, 6.0)

        await self.page.mouse.up(button="left")
        await self.page.mouse.move(approach_x, approach_y, steps=random.randint(4, 10))
        await anyio.sleep(random.uniform(0.02, 0.09))
        await self.page.mouse.move(target_x, target_y, steps=random.randint(2, 6))

        if random.random() < 0.35:
            await anyio.sleep(random.uniform(0.01, 0.04))
            await self.page.mouse.move(
                target_x + random.uniform(-0.8, 0.8),
                target_y + random.uniform(-0.8, 0.8),
                steps=random.randint(1, 3),
            )
            await self.page.mouse.move(target_x, target_y, steps=random.randint(1, 3))

        await anyio.sleep(random.uniform(0.015, 0.07))
        await self.page.mouse.down(button="left")
        await anyio.sleep(random.uniform(0.03, 0.11))
        await self.page.mouse.up(button="left")
        await anyio.sleep(random.uniform(0.01, 0.05))
