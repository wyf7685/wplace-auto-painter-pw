import contextlib
import re
lazy import asyncio
lazy import hashlib
lazy import itertools
lazy import json
lazy import math
lazy import random
lazy from collections.abc import AsyncGenerator, Sequence
lazy from typing import Any, Self

lazy import anyio
lazy from bot7685_ext.wplace.consts import COLORS_NAME
lazy from playwright.async_api import BrowserContext, ConsoleMessage, ElementHandle, Page, Response
lazy from pydantic import SecretStr

lazy from app import exception as ex
lazy from app.browser import get_persistent_context, pw_timeout_error
lazy from app.config import UsersConfig
lazy from app.const import APP_NAME_HUMAN_READABLE as APP_TITLE
lazy from app.const import USER_CONTEXT_DIR, assets
lazy from app.i18n import tr
lazy from app.log import escape_tag
lazy from app.schemas import UserConfig, WplaceUserInfo
lazy from app.utils import logger_wrapper, toast

PAINT_OPEN_SELECTOR = ".disable-pinch-zoom > div.absolute button:has(> .paint-button-content):not(.paint-panel *)"
CANVAS_ZOOM, CANVAS_PX_PER_PIXEL = 15, 8.192


async def _sleep(lo: float, hi: float) -> None:
    await anyio.sleep(random.uniform(lo, hi))


async def _wait_sel(page: Page, sel: str, msg: str, *, ms: int = 10_000, state: Any = "visible") -> ElementHandle:
    try:
        if (el := await page.wait_for_selector(sel, timeout=ms, state=state)) is not None:
            return el
    except pw_timeout_error() as e:
        raise ex.ElementNotFound(msg) from e
    raise ex.ElementNotFound(msg)


class UserContext:
    def __init__(self, user: UserConfig) -> None:
        self.user, self.log = user, logger_wrapper(user.identifier)
        self._context: BrowserContext | None = None
        self._stack, self._lock = contextlib.AsyncExitStack(), anyio.Lock()

    @classmethod
    @contextlib.asynccontextmanager
    async def create(cls, user: UserConfig) -> AsyncGenerator[Self]:
        self = cls(user)
        async with self._stack:
            yield self

    @contextlib.asynccontextmanager
    async def _open_ctx(self, w: int, h: int, *, headless: bool) -> AsyncGenerator[BrowserContext]:
        d = USER_CONTEXT_DIR / hashlib.sha256(self.user.identifier.encode()).hexdigest()[:16]
        async with get_persistent_context(d, viewport={"width": w, "height": h}, headless=headless) as ctx:
            await ctx.add_init_script(assets.page_init())
            await ctx.add_cookies(self.user.credentials.to_pw_cookies())
            yield ctx

    @contextlib.asynccontextmanager
    async def new_page(self) -> AsyncGenerator[Page]:
        async with self._lock:
            if (ctx := self._context) is None:
                b, k = tr("notification.open_browser.body"), tr("notification.open_browser.confirm")
                run = anyio.to_thread.run_sync
                await run(lambda: toast.notify_with_button(APP_TITLE, b, button=k), abandon_on_cancel=True)
                ctx = self._context = await self._stack.enter_async_context(self._open_ctx(1280, 720, headless=False))
                self.log.success("Browser context created")
        page = await ctx.new_page()
        for other in (x for x in ctx.pages if x is not page):
            with contextlib.suppress(Exception):
                await other.close()
        try:
            yield page
        finally:
            with anyio.CancelScope(shield=True):
                for fn in (ctx.new_page, page.close):
                    with contextlib.suppress(Exception):
                        await fn()

    @contextlib.asynccontextmanager
    async def new_background_page(self) -> AsyncGenerator[tuple[BrowserContext, Page]]:
        cm = contextlib.nullcontext(self._context) if self._context else self._open_ctx(1920, 1080, headless=True)
        async with cm as ctx, await ctx.new_page() as page:
            yield ctx, page

    async def fetch_user_info(self) -> WplaceUserInfo:
        expected = self.user.credentials
        async with self.new_background_page() as (ctx, page):
            if not (resp := await page.goto("https://backend.wplace.live/me", wait_until="networkidle")):
                raise ex.FetchFailed("Failed to fetch user info")
            text, cookies = await resp.text(), await ctx.cookies()
        creds, changed = expected.model_copy(), False
        for ck in cookies:
            if ck.get("domain", "").endswith("wplace.live") and isinstance(val := ck.get("value"), str):
                if (n := ck.get("name")) == "j" and val != creds.token.get_secret_value():
                    creds.token, changed = SecretStr(val), True
                elif n == "cf_clearance" and (not (cf := creds.cf_clearance) or val != cf.get_secret_value()):
                    creds.cf_clearance, changed = SecretStr(val), True
        if changed and UsersConfig.update_credentials(self.user.identifier, creds, expected=expected):
            self.user.credentials = creds
            self.log.info("Updated credentials from fetched cookies")
        try:
            if isinstance(data := json.loads(text), dict) and ((s := data.get("status") == 401) or data.get("error")):
                raise ex.TokenExpired("Token expired" if s else f"Unrecognized error: {str(data['error'])[:200]}")
            return WplaceUserInfo.model_validate(data)
        except json.JSONDecodeError as e:
            self.log.warning(f"Failed to decode user info JSON: {escape_tag(repr(text[:300]))}")
            raise ex.FetchFailed("Failed to decode user info") from e
        except ValueError as e:
            raise ex.FetchFailed("Failed to parse user info") from e


class WplacePage:
    page: Page

    def __init__(self, context: UserContext, key: str) -> None:
        self.log, self._key, self.bridge_id = context.log, key, f"bridge-{key}"
        self.has_captcha = self.submit_succeeded = False
        self.captcha_resolved, self._paint_response_tasks = anyio.Event(), set[asyncio.Task[None]]()
        self.paint_error: Exception | None = None

    @classmethod
    @contextlib.asynccontextmanager
    async def create(cls, context: UserContext, script_data: list[Any]) -> AsyncGenerator[Self]:
        self = cls(context, script_data[0])
        async with context.new_page() as page:
            page.on("console", self._on_console_log)
            page.on("response", self._on_response)
            await page.add_init_script(assets.paint_btn(script_data))
            await page.goto("https://wplace.live/", timeout=60_000, wait_until="domcontentloaded")
            await _wait_sel(page, PAINT_OPEN_SELECTOR, "Paint opener not found, is the injected script broken?")
            self.page = page
            try:
                yield self
            finally:
                await self.wait_for_paint_responses()
                del self.page

    def _on_console_log(self, msg: ConsoleMessage) -> None:
        if not msg.text.startswith(self._key):
            return
        topic, _, raw = msg.text.removeprefix(self._key).lstrip().partition(" ")
        body = re.sub(r"[\x00-\x1f\x7f]+", " ", raw).strip()[:500]
        if topic == "version":
            self.log.info(f"WPlace Version: <y>{escape_tag(body)}</>")
        elif topic == "submit-success":
            self.log.success("Paint submit <g>success</>")
            self.submit_succeeded, self.has_captcha = True, False
            self.captcha_resolved.set()
        elif topic == "submit-error":
            self.log.error(f"Paint submit <r>error</>: <r>{escape_tag(body)}</>")
            self._record_paint_error(self.paint_error or ex.PaintRequestFailed(body))

    def _on_response(self, response: Response) -> None:
        if response.url == "https://backend.wplace.live/paint" and response.request.method == "POST":
            self._paint_response_tasks.add(asyncio.create_task(self._read_paint_response(response)))

    async def _read_paint_response(self, response: Response) -> None:
        if response.ok:
            return
        st, hdrs, data = response.status, response.headers, object()
        if st != 401 and not hdrs.get("x-block-reason") and not hdrs.get("cf-mitigated"):
            try:
                with anyio.fail_after(10):
                    text = await response.text()
            except TimeoutError:
                self._record_paint_error(ex.PaintRequestFailed(f"Paint response timeout (HTTP {st})", status=st))
                return
            except Exception:
                self.log.exception("Failed to read paint response")
                return
            data = text[:300]
            with contextlib.suppress(Exception):
                data = p if isinstance(p := json.loads(text), dict) else str(p)[:300]
            self.log.debug(f"Paint Response: {escape_tag(repr(data))}")
        if self.submit_succeeded:
            return
        code, cf = (d := data if isinstance(data, dict) else {}).get("error"), hdrs.get("cf-mitigated", "").lower()
        if (reason := hdrs.get("x-block-reason", "").lower()) in {"integrity", "tor"}:
            self._record_paint_error(ex.PaintRequestBlocked(f"Paint request blocked by server policy: {reason}"))
        elif st == 401:
            self._record_paint_error(ex.TokenExpired("Authentication token expired during paint submit"))
        elif cf == "challenge" or (isinstance(data, str) and "html" in data.lower()) or code == "challenge-required":
            self.has_captcha = True
        elif code == "timeout":
            suf = f" (durationMs={dur})" if isinstance(dur := d.get("durationMs"), int | float) else ""
            self._record_paint_error(ex.PaintAccountBanned(f"Paint request returned timeout; banned{suf}"))
        elif code != "verification-required":
            c = code if isinstance(code, str) else None
            msg = f"Paint request failed: {c}" if c is not None else f"HTTP {st}: {data!r}"
            self._record_paint_error(ex.PaintRequestFailed(msg, status=st, code=c))

    def _record_paint_error(self, error: Exception) -> None:
        self.paint_error = error
        self.captcha_resolved.set()

    async def wait_for_paint_responses(self) -> None:
        while tasks := tuple(self._paint_response_tasks):
            await asyncio.gather(*tasks)
            self._paint_response_tasks.difference_update(tasks)

    @contextlib.asynccontextmanager
    async def open_paint_panel(self) -> AsyncGenerator[Self]:
        if cb := await self.page.query_selector('.modal[open] button[aria-label="Close"]'):
            await cb.click()
        await (await _wait_sel(self.page, PAINT_OPEN_SELECTOR, "No visible paint opener found on the page")).click()
        await _wait_sel(self.page, f"#{self.bridge_id}", "Submit bridge not found in paint panel", state="attached")
        try:
            yield self
        finally:
            if cb := await self.page.query_selector('.paint-panel button.paint-panel-action[aria-label="Close"]'):
                await cb.click()

    async def select_color(self, color_id: int) -> None:
        await (await _wait_sel(self.page, f"#color-{color_id}", f"Color #{color_id} not found", ms=5_000)).click()
        self.log.debug(f"Selected color <g>{COLORS_NAME[color_id]}</>(id=<c>{color_id}</>)")

    async def _wait_detached(self, sel: str, timeout_ms: int) -> bool:
        ok = False
        with contextlib.suppress(pw_timeout_error()):
            await self.page.wait_for_selector(sel, timeout=timeout_ms, state="detached")
            ok = True
        await self.wait_for_paint_responses()
        if self.paint_error is not None:
            raise self.paint_error
        return ok

    async def submit(self) -> None:
        if (bridge := await self.page.query_selector(sel := f"#{self.bridge_id}")) is None:
            raise ex.ElementNotFound("Submit bridge not found, is the injected script broken?")
        await bridge.evaluate("(el) => el.runSubmit()")
        if not await self._wait_detached(sel, 10_000):
            if self.has_captcha:
                self.log.warning("Captcha detected after triggering submit; waiting for manual resolution...")
                toast.notify(APP_TITLE, tr("notification.captcha.body"), duration=toast.Duration.Long)
                await self.captcha_resolved.wait()
            await self._wait_detached(sel, 5_000)
        if not self.submit_succeeded:
            raise ex.PaintRequestFailed("Paint submit did not report success")

    @property
    def current_center_px(self) -> tuple[int, int]:
        if (vp := self.page.viewport_size) is None:
            raise RuntimeError("Viewport size is not available")
        return vp["width"] // 2, vp["height"] // 2

    async def _prep(self, x: float, y: float, lo: int = 3, hi: int = 7, t: float = 0.08) -> Any:
        m = self.page.mouse
        await m.up(button="left")
        await m.move(x, y, steps=random.randint(lo, hi))
        await _sleep(0.02, t)
        return m

    async def _move_by_pixel(self, dx: int, dy: int) -> None:
        if not dx and not dy:
            await _sleep(0.01, 0.03)
            return
        u, ri, rr = random.uniform, random.randint, random.random
        (cx, cy), vx, vy = self.current_center_px, -dx * CANVAS_PX_PER_PIXEL, -dy * CANVAS_PX_PER_PIXEL
        sx, sy, dist = cx + u(-2.5, 2.5), cy + u(-2.5, 2.5), math.hypot(vx, vy)
        (tx, ty), (nx, ny), m = (sx + vx, sy + vy), (-vy / dist, vx / dist), await self._prep(sx, sy)
        try:
            await m.down(button="left")
            await _sleep(0.02, 0.07)
            amp = (u(0.6, 2.8) + (u(0.4, 1.6) if dist > 120 else 0.0)) * (-1 if rr() < 0.45 else 1)
            steps = max(8, min(40, int(dist / u(16.0, 24.0))))
            for idx in range(1, steps + 1):
                k = (p := idx / steps) * math.pi
                e, c, j = 0.5 - 0.5 * math.cos(k), math.sin(k) * amp, max(0.0, 1 - abs(0.5 - p) * 1.8)
                await m.move(sx + vx * e + nx * c + u(-0.6, 0.6) * j, sy + vy * e + ny * c + u(-0.6, 0.6) * j)
                if idx < steps and rr() < 0.12:
                    await _sleep(0.004, 0.018)
            if rr() < 0.35:
                await m.move(tx + u(-1, 1), ty + u(-1, 1), steps=ri(2, 4))
                await _sleep(0.01, 0.04)
            await m.move(tx, ty, steps=ri(2, 4))
            await self.page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            await _sleep(0.2, 0.25)
        finally:
            with anyio.CancelScope(shield=True):
                await m.up(button="left")
        await _sleep(0.05, 0.16)

    async def move_by_pixel(self, dx: int, dy: int, max_step: int = 30) -> None:
        if max_step <= 0:
            raise ValueError("max_step must be greater than 0")
        rx, ry, u = dx, dy, random.uniform
        while rx or ry:
            r = 1.0 if abs(rx) <= max_step and abs(ry) <= max_step else u(0.45, 0.8)
            sx = rx if r == 1.0 else round(max(-max_step, min(max_step, rx * r))) or ((rx > 0) - (rx < 0))
            sy = ry if r == 1.0 else round(max(-max_step, min(max_step, ry * r))) or ((ry > 0) - (ry < 0))
            await self._move_by_pixel(sx, sy)
            rx, ry = rx - sx, ry - sy
            if rx or ry:
                await anyio.sleep(u(0.03, 0.12) + (u(0.08, 0.25) if random.random() < 0.12 else 0))

    async def paint_space_drag(self, offsets: Sequence[tuple[int, int]]) -> None:
        if not offsets or any(max(abs(b[0] - a[0]), abs(b[1] - a[1])) > 1 for a, b in itertools.pairwise(offsets)):
            raise ValueError("offsets must be non-empty and adjacent")
        (cx, cy), px = self.current_center_px, CANVAS_PX_PER_PIXEL
        m = await self._prep(cx + offsets[0][0] * px, cy + offsets[0][1] * px)
        try:
            await self.page.keyboard.down("Space")
            for ox, oy in offsets[1:]:
                await m.move(cx + ox * px, cy + oy * px, steps=random.randint(2, 4))
                await _sleep(0.01, 0.04)
        finally:
            with anyio.CancelScope(shield=True):
                await self.page.keyboard.up("Space")
        await _sleep(0.03, 0.12)

    async def click_current_pixel(self) -> None:
        (cx, cy), u, ri = self.current_center_px, random.uniform, random.randint
        tx, ty = cx + u(-0.6, 0.6), cy + u(-0.6, 0.6)
        await (m := await self._prep(tx + u(-6, 6), ty + u(-6, 6), 4, 10, 0.09)).move(tx, ty, steps=ri(2, 6))
        if random.random() < 0.35:
            await _sleep(0.01, 0.04)
            await m.move(tx + u(-0.8, 0.8), ty + u(-0.8, 0.8), steps=ri(1, 3))
            await m.move(tx, ty, steps=ri(1, 3))
        await _sleep(0.015, 0.07)
        await m.down(button="left")
        await _sleep(0.03, 0.11)
        await m.up(button="left")
        await _sleep(0.01, 0.05)
