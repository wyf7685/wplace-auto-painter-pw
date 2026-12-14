from typing import Any, Literal, NamedTuple
lazy import itertools
lazy import random
lazy import time
lazy import uuid
lazy from collections import deque
lazy from collections.abc import Callable, Iterable
lazy from datetime import datetime, timedelta

import anyio
lazy import httpx2
lazy from bot7685_ext.wplace import ColorEntry, compare, compose_tiles, group_adjacent
lazy from bot7685_ext.wplace.consts import COLORS_NAME, ColorName

from app.log import escape_tag, log_prefix_width, logger
lazy from app.config import GlobalConfig, UserConfig, UsersConfig
lazy from app.exception import FetchFailed, PaintFinished, PaintRequestFailed, RetryableError, ShouldQuit, TokenExpired
lazy from app.schemas import PurchaseMaxChargeConfig, TemplateConfig, WplacePixelCoords, WplaceUserInfo
lazy from app.utils import draw_ansi, flatten_exception_group, is_token_expired, logger_wrapper
lazy from app.wplace.page import CANVAS_ZOOM, UserContext, WplacePage
lazy from app.wplace.resolver import resolve_js

logger = logger.opt(colors=True)
COLORS_CLAIMER_LOCK = anyio.Lock()
CLAIMED_COLORS: set[ColorName] = set()
SPACE_DRAG_MAX_RADIUS, _DIRS = 20, tuple((dx, dy) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dx or dy)
WPLACE_APP_URL, WPLACE_PURCHASE_API_URL = "https://wplace.live/", "https://backend.wplace.live/purchase"
_PURCHASE_SCRIPT = """async ({url, product}) => { const r = await fetch(url, {method: "POST",
  credentials: "include", body: JSON.stringify({product}), signal: AbortSignal.timeout(20_000)});
  return {status: r.status, body: await r.text(), cfMitigated: r.headers.get("cf-mitigated")}; }"""


class Pixel(NamedTuple):
    x: int
    y: int
    color: int


def _d(a: tuple[int, int] | Pixel, b: tuple[int, int] | Pixel) -> int:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]))


def plan_space_drag_strokes(pixels: Iterable[Pixel], max_radius: int = SPACE_DRAG_MAX_RADIUS) -> list[list[Pixel]]:
    if max_radius <= 0:
        raise ValueError("max_radius must be greater than 0")
    by_color: dict[int, dict[tuple[int, int], Pixel]] = {}
    for px in pixels:
        by_color.setdefault(px.color, {})[(px.x, px.y)] = px
    strokes: list[list[Pixel]] = []
    for pm in by_color.values():
        pending, g = set(pm), {pt: i for i, pt in enumerate(pm)}.__getitem__
        for anc in pm:
            if anc in pending:
                pending.remove(anc)
                stroke, valid = [anc], {pt for pt in pm if _d(pt, anc) <= max_radius}
                while pending:
                    seen, q, ext = {stroke[-1]}, deque[tuple[tuple[int, int], ...]]([(stroke[-1],)]), ()
                    while q and not ext:
                        (cx, cy) = (path := q.popleft())[-1]
                        for pt in sorted({(cx + dx, cy + dy) for dx, dy in _DIRS} & valid - seen, key=g):
                            seen.add(pt)
                            if pt in pending:
                                ext = (*path[1:], pt)
                                break
                            q.append((*path, pt))
                    if not ext:
                        break
                    stroke.extend(ext)
                    pending.remove(ext[-1])
                strokes.append([pm[pt] for pt in stroke])
    return strokes


async def _paint_pixels(mode: str, pixels: list[Pixel], page: WplacePage, paint: Any, log: Any) -> None:
    if mode == "click":
        st = [[p] for p in pixels]
    elif mode == "space_drag_retrace":
        st = await anyio.to_thread.run_sync(plan_space_drag_strokes, pixels)
    else:
        st = []
        for p in pixels:
            if not st or p.color != (s := st[-1])[-1].color or _d(p, s[-1]) > 1 or _d(p, s[0]) > SPACE_DRAG_MAX_RADIUS:
                st.append([])
            st[-1].append(p)
    if not st:
        return
    anchor, u, cn, drag = st[0][0], random.uniform, COLORS_NAME, mode != "click"
    for stroke in st:
        if (ac := anchor.color) != (fc := (first := stroke[0]).color):
            await anyio.sleep(u(0.5, 1.5))
            log.info(f"Switching color: <g>{cn[ac]}</>(id=<c>{ac}</>) -> <g>{cn[fc]}</>(id=<c>{fc}</>)")
            await paint.select_color(fc)
            await anyio.sleep(u(0.5, 1.5))
        await page.move_by_pixel(first.x - anchor.x, first.y - anchor.y)
        anchor, ax, ay = first, first.x, first.y
        await (page.paint_space_drag([(p.x - ax, p.y - ay) for p in stroke]) if drag else page.click_current_pixel())
        if random.random() < 0.02:
            log.debug(f"Taking a short break for <y>{(t := u(0.5, 2.0)):.2f}</> seconds...")
            await anyio.sleep(t)


async def _post_purchase(context: UserContext, pt: Literal["max_charges", "charges"], amount: int) -> None:
    payload = {"url": WPLACE_PURCHASE_API_URL, "product": {"id": 70 if pt == "max_charges" else 80, "amount": amount}}
    try:
        async with context.new_background_page() as (_, page):
            await page.goto(WPLACE_APP_URL, timeout=60_000, wait_until="domcontentloaded")
            res = await page.evaluate(_PURCHASE_SCRIPT, payload)
    except Exception as e:
        raise FetchFailed(f"Purchase request failed: {e!r}") from e
    st, body = (res.get("status"), res.get("body")) if isinstance(res, dict) else (None, None)
    if not isinstance(st, int) or not isinstance(body, str):
        raise FetchFailed(f"Purchase returned an invalid response: {res!r}")
    if st == 401:
        raise TokenExpired("Authentication token expired during purchase")
    if st != 200:
        if isinstance(cf := res.get("cfMitigated"), str) and cf.lower() == "challenge":
            raise FetchFailed("Purchase request was challenged by Cloudflare")
        raise FetchFailed(f"Purchase failed with HTTP {st}" + (f": {d[:500]}" if (d := body.strip()) else ""))


async def process_purchase(context: UserContext, info: WplaceUserInfo) -> bool:
    if (ap := context.user.auto_purchase) is None:
        return False
    c, amt = info.charges, (info.droplets - ap.retain_droplets) // 500
    if isinstance(ap, PurchaseMaxChargeConfig) and ap.target_max is not None:
        amt = min((ap.target_max - c.max) // 5, amt)
    if amt <= 0:
        return False
    (getattr(context, "log", None) or logger).info(f"Auto-purchasing {ap.type}: max=<y>{c.max}</>, amt=<y>{amt}</>")
    await _post_purchase(context, ap.type, amt)
    return True


async def download_preview(c1: WplacePixelCoords, c2: WplacePixelCoords) -> bytes:
    c1, c2, sem, t0 = *c1.fix_with(c2), anyio.Semaphore(4), time.perf_counter()
    tiles: dict[tuple[int, int], bytes] = {}
    logger.info(f"Downloading preview from <y>{c1.human_repr()}</> to <y>{c2.human_repr()}</>")

    async def fetch(x: int, y: int) -> None:
        errs: list[Exception] = []
        async with sem:
            for _ in range(3):
                try:
                    r = await client.get(f"https://backend.wplace.live/files/s0/tiles/{x}/{y}.png")
                    tiles[(x, y)] = r.raise_for_status().read()
                    break
                except (httpx2.ConnectError, httpx2.TimeoutException, httpx2.HTTPStatusError) as err:
                    errs.append(err)
                    await anyio.sleep(1)
            else:
                raise ExceptionGroup("All 3 tile attempts failed", errs) from errs[0]

    async with httpx2.AsyncClient(proxy=GlobalConfig.load().proxy) as client, anyio.create_task_group() as tg:
        for x, y in c1.all_tile_coords(c2):
            tg.start_soon(fetch, x, y)
    logger.info(f"Downloaded <g>{len(tiles)}</> tiles (<y>{time.perf_counter() - t0:.2f}</>s)")
    return await compose_tiles([*tiles.items()], c1.as_tuple(), c2.as_tuple(), None)


async def calc_template_diff(cfg: TemplateConfig, *, include_pixels: bool = False) -> list[ColorEntry]:
    actual, t0 = await download_preview(*cfg.get_coords()), time.perf_counter()
    diff = await compare(cfg.read_bytes(), actual, include_pixels, template_crop=cfg.crop_area)
    logger.info(f"Template diff (<y>{sum(e.count for e in diff)}</> px) in <y>{time.perf_counter() - t0:.3f}</>s")
    return diff


class Painter:
    def __init__(self, user: UserConfig) -> None:
        self.user, self.log, self._paint_charge_limit = user, logger_wrapper(user.identifier), float("inf")
        self._context: UserContext | None = None
        self._user_info_cache: tuple[WplaceUserInfo, datetime] | None = None

    async def get_user_info(self, *, refresh: bool = False) -> WplaceUserInfo:
        if not refresh and (c := self._user_info_cache) is not None and datetime.now() - c[1] < timedelta(seconds=30):
            return c[0]
        self._user_info_cache = None
        assert self._context is not None
        info, now = await self._context.fetch_user_info(), datetime.now()
        self._user_info_cache, ch, rem = (info, now), info.charges, info.charges.remaining_secs()
        msg = f"Droplets: 💧 <y>{info.droplets}</> | Charge: 🎨 <y>{ch.count:.2f}</>/<y>{ch.max}</>"
        self.log.info(f"{msg} | Recovers in <y>{rem:.0f}</>s (<g>{now + timedelta(seconds=rem):%Y-%m-%d %H:%M:%S}</>)")
        return info

    async def paint_pixels(self, info: WplaceUserInfo) -> bool:
        res, u, own = await resolve_js(), self.user, info.own_colors
        ranks, t, area = u.preferred_colors_rank(), u.template, u.selected_area
        for idx, tpl in enumerate([t.crop(area), t] if area else [t]):
            diff, entries, total = await calc_template_diff(tpl, include_pixels=True), [], 0
            for e in sorted(diff, key=lambda e: (-ranks[e.id], e.is_paid, e.name in own, e.count), reverse=True):
                if e.count > 0 and e.name in own and e.name not in CLAIMED_COLORS:
                    self.log.info(f"Select color: <g>{e.name}</> (<y>{e.count}</> px)")
                    entries.append(e)
                    total += e.count
                if total >= info.charges.count * 0.9 or total >= self._paint_charge_limit:
                    break
            if entries:
                break
            if idx == 0 and area is not None:
                self.log.warning("Selected area complete or busy; falling back to full template.")
        else:
            self.log.warning("No available colors to paint the template.")
            raise PaintFinished("No colors available to paint")
        base, pw = tpl.get_coords()[0], log_prefix_width(__name__, "INFO", u.identifier)
        await draw_ansi(tpl.read_bytes(), write_line=self.log.info, prefix_length=pw, template_crop=tpl.crop_area)
        claimed: set[ColorName] = set()
        try:
            async with COLORS_CLAIMER_LOCK:
                if not (claimed := {e.name for e in entries} - CLAIMED_COLORS):
                    return False
                CLAIMED_COLORS.update(claimed)
            groups = await group_adjacent([(x, y, e.id) for e in entries if e.name in claimed for x, y in e.pixels])
            ordered = sorted((Pixel(*p) for g in groups for p in g), key=lambda p: ranks[p[2]])
            cap = len(ordered) if (mp := u.max_paint_charges) is None else int(mp * random.uniform(0.95, 1.05))
            if (cnt := int(min(int(info.charges.count), len(ordered), self._paint_charge_limit, cap))) <= 0:
                return False
            self.log.info(f"Preparing to paint <y>{len(pixels := ordered[:cnt])}</> pixels...")
            pts = [[*base.offset(x, y).as_dtuple(), cid] for x, y, cid in pixels]
            lat_lon = [*base.offset(*pixels[0][:2]).to_lat_lon()]
            sd = [uuid.uuid4().hex[:8], pts, res.modules, lat_lon, CANVAS_ZOOM, res.patch_version]
            assert self._context is not None
            async with WplacePage.create(self._context, sd) as page:
                await anyio.sleep(random.uniform(3, 7))
                async with page.open_paint_panel() as paint:
                    await anyio.sleep(random.uniform(0.5, 1.5))
                    await paint.select_color(pixels[0].color)
                    await _paint_pixels(u.paint_input_mode, pixels, page, paint, self.log)
                    await anyio.sleep(random.uniform(3, 7))
                    await paint.submit()
        finally:
            CLAIMED_COLORS.difference_update(claimed)
        return True

    async def _run_once(self) -> float:
        if is_token_expired(self.user.credentials.token.get_secret_value()):
            raise TokenExpired("Token expired")
        assert self._context is not None
        info, painted, mc = await self.get_user_info(), False, self.user.min_paint_charges
        if info.charges.count < mc:
            self.log.warning(f"Not enough charges (<y>{info.charges.count:.1f}</> < <y>{mc}</>)")
        elif painted := await self.paint_pixels(info):
            info = await self.get_user_info(refresh=True)
        if await process_purchase(self._context, info):
            info = await self.get_user_info(refresh=True)
        if painted and info.charges.count >= mc:
            return 0
        if painted and (area := self.user.selected_area) is not None:
            diff = await calc_template_diff(self.user.template.crop(area), include_pixels=False)
            for i, e in enumerate(sorted((x for x in diff if x.count), key=lambda x: x.count, reverse=True)[:5], 1):
                self.log.info(f" {i}. <g>{e.name}</>: <y>{e.count}</> pixels")
        u, ch = random.uniform, info.charges
        w = min(14400 + u(-600, 600), ch.remaining_secs() * u(0.85, 0.95)) if painted else None
        w = max(600 + u(-120, 120), ch.secs_until(mc)) if w is None else w
        eta = f"{datetime.now() + timedelta(seconds=w):%Y-%m-%d %H:%M:%S}"
        self.log.info(f"Sleeping <y>{w / 60:.2f}</> min (next at <g>{eta}</>)")
        return w

    def _retry(self, title: str, wait: float) -> float:
        self.log.exception(title)
        self.log.warning(f"Sleeping <y>{wait / 60:.2f}</> minutes before retrying...")
        return wait

    async def _run_once_with_catch(self) -> float | None:
        retry_at, done, wait, u = None, False, 0.0, random.uniform
        try:
            wait = await self._run_once()
        except* PaintFinished as eg:
            self.log.warning(f"{type(e := next(flatten_exception_group(eg))).__name__}: {e}; exiting paint loop")
            done = True
        except* ShouldQuit:
            raise
        except* RetryableError as eg:
            retry_at = max(e.retry_at for e in flatten_exception_group(eg))
            wait = self._retry("Recoverable error occurred", max(1.0, retry_at - time.monotonic()))
        except* PaintRequestFailed:
            wait = self._retry("Paint request failed", u(5, 10) * 60)
        except* httpx2.RequestError:
            wait = self._retry("Request error occurred", u(0.5, 1.5) * 60)
        except* Exception:
            wait = self._retry("An error occurred", u(1, 3) * 60)
        return None if done else (max(wait, max(1.0, retry_at - time.monotonic())) if retry_at is not None else wait)

    async def run(self) -> None:
        while True:
            async with UserContext.create(self.user) as self._context:
                for cycle in itertools.count():
                    self._paint_charge_limit = random.uniform(5, 15) if cycle == 0 else float("inf")
                    if (wait := await self._run_once_with_catch()) is None:
                        return
                    if wait > 0:
                        break
                    if cycle == 0:
                        await anyio.sleep(random.uniform(0.5, 2.5))
            self._context = None
            await anyio.sleep(max(wait, 0))


async def setup_paint(on_user_failed: Callable[[str], None] | None = None) -> bool:
    failed = False

    async def run_user(user: UserConfig) -> None:
        nonlocal failed
        try:
            await Painter(user).run()
        except Exception:
            failed = True
            logger.exception(f"Paint loop failed for user: <lm>{escape_tag(user.identifier)}</>")
            if on_user_failed is not None:
                on_user_failed(user.identifier)

    async with anyio.create_task_group() as tg:
        for idx, user in enumerate(UsersConfig.load().users):
            if idx:
                await anyio.sleep(30)
            logger.info(f"Starting paint loop for user: <lm>{escape_tag(user.identifier)}</>")
            tg.start_soon(run_user, user)
    return not failed
