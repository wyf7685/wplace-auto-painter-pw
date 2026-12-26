from dataclasses import dataclass
from typing import TYPE_CHECKING
lazy import asyncio

import anyio
lazy from playwright.async_api import Error as PlaywrightError
lazy from playwright.async_api import Response

from app.exception import TokenExpired
from app.log import logger

from .config import AlbumConfig, Balanced
from .model import ALBUM_SIZE, AlbumResponse, Player
from .purchase import FINAL_ROUND, Purchase, energy_goal, plan_purchase, threshold

if TYPE_CHECKING:
    from playwright.async_api import Locator, Page

    from .progress import ProgressTracker

logger = logger.opt(colors=True)
# Focusing a second account interrupts the first window's native pointer repeat.
_HOUSE_LOCK = anyio.Lock()

BACKEND = "https://backend.wplace.live"
ALBUM = f"{BACKEND}/album"


def _received(before: Player, after: Player) -> str:
    items = []
    for sticker, count in after.stock.items():
        previous = before.stock.get(sticker, 0)
        if count <= previous:
            continue
        name = sticker if sticker.isascii() and sticker.isalpha() and len(sticker) <= 32 else "unknown"
        fresh = " (new)" if not previous and sticker not in before.placed else ""
        items.append(f"{name} x{count - previous}{fresh}")
    return ", ".join(items) or "no inventory gain"


async def _read(response: Response) -> AlbumResponse:
    if response.status == 401:
        raise TokenExpired("Authentication expired during album request")
    if response.status != 200:
        path = response.url.partition("?")[0].removeprefix(ALBUM)
        raise RuntimeError(f"Album {path} failed: HTTP {response.status}")
    return AlbumResponse.model_validate_json(await response.body())


def _log_batch(player: Player, updated: Player | None) -> None:
    if updated is None or updated.clicks <= player.clicks:
        raise RuntimeError("House hold made no progress")
    logger.debug(
        "House batch: <g>+{} taps</>, energy <y>{}</> -> <y>{}</>, gold <g>{:+d}</>, "
        "pack progress <c>{}</> -> <c>{}</>",
        updated.clicks - player.clicks,
        player.energy,
        updated.energy,
        updated.gold - player.gold,
        player.bar,
        updated.bar,
    )
    if updated.packs > player.packs:
        logger.info("Packs earned: <g>+{}</> (available=<y>{}</>)", updated.packs - player.packs, updated.packs)


@dataclass
class _Cycle:
    initial_clicks: int
    holds: int = 0
    opened: int = 0
    pasted: int = 0
    trades: int = 0
    spent: int = 0

    def record_opens(self, before: Player, response: AlbumResponse) -> None:
        opens = response.opens
        if not opens:
            return
        after = response.me
        assert after is not None
        # The server can place extra stickers from duplicate trades not listed in opens.
        completed = after.copies - before.copies
        gained = completed * ALBUM_SIZE + len(after.placed) - len(before.placed)
        self.opened += len(opens)
        self.pasted += gained
        logger.info("Auto-opened <c>{}</> packs: placed <g>+{}</>, completed <g>+{}</>", len(opens), gained, completed)


class AlbumPage:
    def __init__(self, page: Page, progress: ProgressTracker | None = None) -> None:
        self.page = page
        self.house = page.locator(".cell.mine .building")
        self.dialog = page.locator("#christmas-album #dialog[open]")
        self.progress = progress
        self._cycle: _Cycle | None = None

    def _publish(self, state: AlbumResponse) -> None:
        progress = self.progress
        cycle = self._cycle
        if progress is None or cycle is None or state.me is None:
            return
        progress.observe_album(
            state,
            holds=cycle.holds,
            taps=state.me.clicks - cycle.initial_clicks,
            opened=cycle.opened,
            pasted=cycle.pasted,
            trades=cycle.trades,
            spent=cycle.spent,
        )

    async def open(self) -> AlbumResponse:
        self.page.set_default_timeout(15_000)
        # A saved map position inside the village can load the album before the menu click.
        async with self.page.expect_response(f"{ALBUM}/me", timeout=90_000) as album:
            async with self.page.expect_response(f"{BACKEND}/me", timeout=60_000) as login:
                await self.page.goto("https://wplace.live/", wait_until="domcontentloaded", timeout=60_000)
            response = await login.value
            if response.status == 401:
                raise TokenExpired("Authentication expired during album login")
            if response.status != 200:
                raise RuntimeError(f"Login failed: HTTP {response.status}")
            await response.body()
            await self.page.locator('button[aria-label="Christmas Album"]').click()
        state = await _read(await album.value)
        if state.me is not None:
            await self.house.wait_for()
        return state

    async def _click(self, button: Locator, path: str) -> AlbumResponse:
        async with self.page.expect_response(
            lambda r: r.url == f"{ALBUM}/{path}" and r.request.method == "POST",
        ) as pending:
            await button.click()
        state = await _read(await pending.value)
        if state.me is None:
            raise RuntimeError("Album membership lost")
        return state

    async def _join(self) -> AlbumResponse:
        await self.dialog.locator('button[data-action="settle"]').click()
        logger.info("Joining <g>Christmas Album</> with automatic village placement")
        try:
            state = await self._click(self.page.locator("#christmas-album #choose #any"), "join")
        except PlaywrightError, RuntimeError, ValueError:
            # The server may have built the village even if the response was lost.
            logger.warning("Checking album membership after an unconfirmed join")
            state = await self.open()
            if state.me is None:
                raise
        else:
            await self.house.wait_for()
        logger.success("Joined <g>Christmas Album</>")
        return state

    async def _buy(self, player: Player, order: Purchase) -> AlbumResponse:
        if order.item == "packs":
            # The same button opens a pack instead of the shop when inventory is nonempty.
            await self.page.locator("#nav #open-packs:not(.available)").click()
            action, path, label = f"pay:{order.count}", "packs/buy", ".offer-price"
        else:
            await self.page.locator("#resources #gold").click()
            action, path, label = f"buy:{order.item}", "upgrades/buy", ".charm strong"
            if order.item == "mouse":
                action, path = "mouse", "mice/buy"
        button = self.dialog.locator(f'button[data-action="{action}"]')
        await button.wait_for()
        if not await button.is_enabled():
            raise RuntimeError(f"Purchase unavailable: {action}")
        quote = (await button.locator(label).inner_text()).strip()
        # The English shop displays grouped prices for ten-packs.
        if quote not in (str(order.price), f"{order.price:,}"):
            raise RuntimeError(f"Unexpected {action} price; expected {order.price} gold")
        logger.info("Buying <c>{} x{}</> for <y>{}</> gold", order.item, order.count, order.price)
        state = await self._click(button, path)
        order.verify(player, state)
        updated = state.me
        assert updated is not None
        logger.success(
            "Purchased <g>{} x{}</>: gold <y>{}</> -> <y>{}</>, capacity <g>{}</>, mice <c>{}</>",
            order.item,
            order.count,
            player.gold,
            updated.gold,
            updated.capacity,
            updated.mice,
        )
        if order.item == "packs" and state.opens:
            if updated.copies > player.copies:
                logger.info("Album reset cleared <y>{}</> remaining gold", player.gold - order.price)
            await self.page.locator('#dialog[open][data-view="packs"]').wait_for()
            await self.dialog.locator(".opening").wait_for(state="hidden")
        await self._close()
        return state

    async def _hold(self, player: Player) -> AlbumResponse:
        # The site batches taps for two seconds. Releasing the pointer does not flush the batch.
        batches: asyncio.Queue[Response] = asyncio.Queue()

        def capture(response: Response) -> None:
            if response.url == f"{ALBUM}/clicks" and response.request.method == "POST":
                batches.put_nowait(response)

        async with _HOUSE_LOCK:
            await self.page.bring_to_front()
            await self.house.hover()
            empty = self.page.locator("#map:not(.hot) .mine #energy.empty")
            self.page.on("response", capture)
            pressed = True
            try:
                await self.page.mouse.down()
                while True:
                    with anyio.fail_after(15):
                        while pressed and batches.empty():
                            if await empty.is_visible():
                                with anyio.CancelScope(shield=True):
                                    await self.page.mouse.up()
                                pressed = False
                                break
                            if not await self.page.evaluate("document.hasFocus()"):
                                raise RuntimeError("House hold interrupted: window lost focus")
                            await anyio.sleep(0.2)
                        state = await _read(await batches.get())
                    _log_batch(player, state.me)
                    assert state.me is not None
                    if self._cycle is not None:
                        self._cycle.record_opens(player, state)
                    self._publish(state)
                    if not state.me.energy and not state.fever:
                        return state
                    player = state.me
            finally:
                self.page.remove_listener("response", capture)
                if pressed:
                    with anyio.CancelScope(shield=True):
                        await self.page.mouse.up()

    async def _close(self) -> None:
        await self.dialog.locator("#close").click()
        await self.dialog.wait_for(state="hidden")

    async def _pack(self, player: Player) -> AlbumResponse:
        state = await self._click(self.page.locator("#nav #open-packs"), "packs/open")
        if state.me is None or state.me.packs >= player.packs:
            raise RuntimeError("Pack count did not decrease")
        logger.info(
            "Opened pack: <g>{}</>; <y>{}</> remaining<lm>{}</>",
            _received(player, state.me),
            state.me.packs,
            "; Fever active" if state.fever else "",
        )
        await self.page.locator('#dialog[open][data-view="packs"]').wait_for()
        await self.dialog.locator(".opening").wait_for(state="hidden")
        await self._close()
        return state

    async def _sticker(self, player: Player, *, trade: bool) -> AlbumResponse | None:
        # Reopening selects a page with a ready sticker, including after a trade.
        await self.page.locator('#nav button[data-view="albums"]').click()
        await self.page.locator('#dialog[open][data-view="albums"]').wait_for()
        if trade:
            await self.dialog.locator('button[data-action="trade"]').click()
            await self.page.locator('#dialog[open][data-view="trade"]').wait_for()
            button = self.dialog.locator('button[data-action^="exchange:"]:enabled')
            if not await button.count():
                logger.debug("No eligible exchange offered for the remaining duplicates")
                await self._close()
                return None
        else:
            button = self.dialog.locator('button.slot.ready[data-action^="paste:"]:enabled').first
        action = await button.get_attribute("data-action")
        sticker = (action or "").partition(":")[2]
        if not sticker.isalpha() or not player.stock.get(sticker):
            raise RuntimeError("Selected sticker is not in inventory")
        if (trade and player.spare(sticker) < 2) or (not trade and sticker in player.placed):
            raise RuntimeError("Album selection disagrees with inventory")
        selected = self.dialog.locator(f'button[data-action="{action}"]:enabled')
        state = await self._click(selected, "stickers/trade" if trade else "stickers/place")
        updated = state.me
        assert updated is not None
        if trade:
            if updated.stock.get(sticker, 0) >= player.stock[sticker]:
                raise RuntimeError("Trade did not consume stickers")
            logger.info("Traded <c>{} x2</> for <g>{}</>", sticker, _received(player, updated))
        elif updated.copies > player.copies:
            logger.success("Placed <c>{}</> and completed album <g>#{}</>", sticker, updated.copies)
        elif sticker not in updated.placed:
            raise RuntimeError("Sticker not placed")
        else:
            logger.info("Placed <c>{}</>: <g>{}/50</> stickers", sticker, len(updated.placed))
        await self._close()
        return state

    async def cycle(self, config: AlbumConfig, *, combined: bool, early: bool, initial: bool) -> AlbumResponse:
        state = await self.open()
        if state.me is None and config.auto_join:
            state = await self._join()
        if (player := state.me) is None:
            if self.progress is not None:
                self.progress.not_joined()
            logger.info("Join <y>Christmas Album</> manually before running this account")
            return state
        initial_gold = player.gold
        cycle = _Cycle(initial_clicks=player.clicks)
        self._cycle = cycle
        self._publish(state)
        target = threshold(config, player, early=early) if combined else player.target(energy_goal(config, player))
        produce = (
            initial
            or player.energy >= target
            or ((combined or config.auto_purchase is not None) and state.time >= FINAL_ROUND)
        )
        can_trade = config.trade_duplicates
        logger.info(
            "Album cycle: energy=<y>{}</> ({}=<c>{}</>), gold=<y>{}</>, packs=<y>{}</>, "
            "stickers=<g>{}/50</>, completed=<g>{}</>",
            player.energy,
            "initial, target" if initial else "threshold",
            target,
            player.gold,
            player.packs,
            len(player.placed),
            player.copies,
        )
        while (player := state.me) is not None:
            ready = (
                not player.copies
                and config.place_stickers
                and any(n and k not in player.placed for k, n in player.stock.items())
            )
            trade = not player.copies and can_trade and any(player.spare(k) >= 2 for k in player.stock)
            reset = ready and len(player.placed) == ALBUM_SIZE - 1
            if reset and isinstance(config.auto_purchase, Balanced):
                # The last sticker refills energy, so spend even a sub-threshold balance first.
                produce = True
            hold = state.fever or (produce and player.energy > 0)
            unpack = config.open_packs and player.packs > 0
            if reset:
                order = plan_purchase(config, state, "reset")
            elif hold or unpack or ready or trade:
                order = plan_purchase(config, state, "production")
            else:
                order = plan_purchase(config, state, "surplus")

            if order is not None:
                state = await self._buy(player, order)
                cycle.spent += order.price
                if order.item == "packs":
                    cycle.record_opens(player, state)
                self._publish(state)
                if order.item == "cell" or (state.me and state.me.copies > player.copies):
                    produce = True
            elif hold:
                logger.info("Holding house: energy=<y>{}</>, fever=<lm>{}</>", player.energy, state.fever)
                cycle.holds += 1
                state = await self._hold(player)
            elif unpack:
                state = await self._pack(player)
                cycle.opened += 1
                self._publish(state)
                can_trade = config.trade_duplicates
            elif ready:
                placed = await self._sticker(player, trade=False)
                assert placed is not None
                state = placed
                cycle.pasted += 1
                self._publish(state)
                if state.me and state.me.copies > player.copies:
                    produce = True
            elif trade:
                traded = await self._sticker(player, trade=True)
                if traded is None:
                    can_trade = False
                    continue
                state = traded
                cycle.trades += 1
                self._publish(state)
            else:
                break
        final = state.me
        assert final is not None
        logger.info(
            "Cycle finished: holds=<c>{}</>, taps=<c>{}</>, opened=<c>{}</>, placed=<c>{}</>, trades=<c>{}</>; "
            "spent=<y>{}</>, energy=<y>{}</>, gold=<y>{}</> ({:+d}), packs=<y>{}</>, "
            "stickers=<g>{}/50</>, completed=<g>{}</>",
            cycle.holds,
            final.clicks - cycle.initial_clicks,
            cycle.opened,
            cycle.pasted,
            cycle.trades,
            cycle.spent,
            final.energy,
            final.gold,
            final.gold - initial_gold,
            final.packs,
            len(final.placed),
            final.copies,
        )
        return state
