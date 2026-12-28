from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from math import inf, isfinite
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from pydantic import ValidationError

import app.wplace.album.page as page_module
from app.config import UsersConfig
from app.schemas import WplaceCredentials
from app.wplace import session
from app.wplace.album import AlbumConfig, task
from app.wplace.album import runner as album_runner
from app.wplace.album.config import Balanced
from app.wplace.album.model import START, AlbumResponse, Player
from app.wplace.album.page import AlbumPage, _Cycle
from app.wplace.album.progress import (
    RARITY_STICKERS,
    RARITY_TOTALS,
    STICKER_RARITY,
    AlbumProgress,
    ProgressTracker,
    UserRunSnapshot,
    build_album_progress,
    rarity_counts,
)
from app.wplace.album.purchase import Purchase
from app.wplace.album.task import AlbumWindow
from app.wplace.page import UserContext
from app.wplace.paint import Wait


def album_state(
    stamp: int,
    *,
    energy: int = 0,
    gold: int = 0,
    bar: int = 0,
    clicks: int = 0,
    packs: int = 0,
    copies: int = 0,
    placed: tuple[str, ...] = (),
    stock: dict[str, int] | None = None,
    upgrades: list[str] | None = None,
    mice: int = 0,
) -> AlbumResponse:
    return AlbumResponse.model_validate(
        {
            "now": stamp,
            "me": {
                "energy": energy,
                "gold": gold,
                "bar": bar,
                "clicks": clicks,
                "packs": packs,
                "copies": copies,
                "placed": list(placed),
                "stock": stock or {},
                "upgrades": upgrades or [],
                "mice": mice,
            },
        }
    )


def response_body(state: AlbumResponse) -> bytes:
    return state.model_dump_json(by_alias=True).encode()


def test_progress_models_are_immutable_and_reject_non_finite_times() -> None:
    snapshot = UserRunSnapshot(identifier="one", phase="starting")
    assert snapshot.album_window is None
    assert snapshot.album is None
    assert snapshot.album_status == "inactive"
    assert snapshot.paint_retry is False
    with pytest.raises(ValidationError):
        cast("Any", snapshot).phase = "waiting"
    with pytest.raises(ValidationError):
        UserRunSnapshot(identifier="one", phase="waiting", paint_at=inf)
    with pytest.raises(ValidationError):
        UserRunSnapshot(identifier="one", phase="waiting", paint_at=float("nan"))
    with pytest.raises(ValidationError):
        AlbumWindow(eligible_at=inf, preferred_at=inf, latest_at=inf)
    with pytest.raises(ValidationError):
        AlbumWindow(eligible_at=2, preferred_at=1, latest_at=3)

    progress = AlbumProgress(
        energy=1,
        capacity=100,
        gold=2,
        packs=3,
        placed=4,
        copies=5,
        mice=6,
        clicks=7,
        bar=8,
        upgrades=("cell",),
        recharge_seconds=60.0,
        observed_at=datetime(2026, 12, 25, tzinfo=UTC),
    )
    assert progress.holds == progress.taps == progress.opened == 0
    assert progress.pasted == progress.trades == progress.spent == 0
    assert progress.rarity == (0, 0, 0, 0)
    with pytest.raises(ValidationError):
        cast("Any", progress).energy = 9
    for interval in (0, -1, 60.001, 1e306, inf, float("nan")):
        with pytest.raises(ValidationError):
            AlbumProgress.model_validate({**progress.model_dump(), "recharge_seconds": interval})
    with pytest.raises(ValidationError) as error:
        AlbumProgress.model_validate({**progress.model_dump(), "observed_at": "2026-12-25T01:02:03"})
    assert "2026-12-25T01:02:03" not in str(error.value)


def test_paint_identity_change_discards_live_album_only_for_a_different_user() -> None:
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    tracker.begin_album()
    tracker.confirm_identity(123)
    tracker.observe_album(album_state(int(START.timestamp() * 1000), gold=25))
    tracker.begin_paint()
    tracker.confirm_identity(123)
    assert snapshots[-1].album is not None
    assert snapshots[-1].album.gold == 25
    tracker.confirm_identity(456)
    assert snapshots[-1].phase == "painting"
    assert snapshots[-1].album_user_id == 456
    assert snapshots[-1].album is None
    assert snapshots[-1].album_status == "pending"


def test_sticker_rarity_matches_downloaded_site_categories() -> None:
    assert RARITY_TOTALS == (20, 15, 10, 5)
    assert len(STICKER_RARITY) == 50
    assert rarity_counts(sticker for group in RARITY_STICKERS for sticker in group) == (20, 15, 10, 5)
    assert rarity_counts(["ball", "bear", "drum", "santa", "disco", "unknown"]) == (1, 1, 1, 2)
    assert STICKER_RARITY["ball"] == STICKER_RARITY["ghost"] == 0
    assert STICKER_RARITY["bear"] == STICKER_RARITY["penguin"] == 1
    assert STICKER_RARITY["drum"] == STICKER_RARITY["star"] == 2
    assert STICKER_RARITY["santa"] == STICKER_RARITY["disco"] == 3


def test_build_album_progress_maps_server_state_and_last_cycle_totals() -> None:
    stamp = int((START + timedelta(days=2)).timestamp() * 1000)
    state = album_state(
        stamp,
        energy=12,
        gold=34,
        bar=3,
        clicks=99,
        packs=2,
        copies=1,
        placed=("ball", "bear", "santa"),
        stock={"ball": 2},
        upgrades=["cell", "cell", "recharge"],
        mice=2,
    )
    progress = build_album_progress(state, holds=1, taps=5, opened=2, pasted=3, trades=4, spent=200)
    assert progress.energy == 12
    assert progress.capacity == 130
    assert progress.gold == 34
    assert progress.packs == 2
    assert progress.placed == 3
    assert progress.copies == 1
    assert progress.mice == 2
    assert progress.clicks == 99
    assert progress.bar == 3
    assert progress.upgrades == ("cell", "cell", "recharge")
    assert progress.recharge_seconds == 45.0
    assert progress.observed_at == state.time
    assert progress.observed_at.tzinfo is UTC
    assert progress.holds == 1
    assert progress.taps == 5
    assert progress.opened == 2
    assert progress.pasted == 3
    assert progress.trades == 4
    assert progress.spent == 200
    assert progress.rarity == (1, 1, 0, 1)


def test_album_page_cycle_publishes_incremental_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    tracker.starting()
    tracker.begin_album()
    page = object.__new__(AlbumPage)
    page.progress = tracker

    base = int((START + timedelta(days=2)).timestamp() * 1000)
    initial = album_state(base, packs=1)
    unpacked = album_state(base + 1, stock={"ball": 1})
    pasted = album_state(base + 2, stock={"ball": 3}, placed=("ball",))
    traded = album_state(base + 3, stock={"ball": 1}, placed=("ball",))
    purchased = album_state(base + 4, stock={"ball": 1}, placed=("ball",), upgrades=["cell"], gold=80)

    async def open_album() -> AlbumResponse:
        return initial

    async def pack(_player: Player) -> AlbumResponse:
        return unpacked

    async def sticker(_player: Player, *, trade: bool) -> AlbumResponse | None:
        return traded if trade else pasted

    async def buy(_player: Player, order: Purchase) -> AlbumResponse:
        assert order == Purchase(item="cell", price=20)
        return purchased

    orders = iter([None, None, None, Purchase(item="cell", price=20), None])
    plan_phases: list[str] = []

    def plan_purchase(_config: AlbumConfig, _state: AlbumResponse, phase: str) -> Purchase | None:
        plan_phases.append(phase)
        return next(orders)

    monkeypatch.setattr(page, "open", open_album)
    monkeypatch.setattr(page, "_pack", pack)
    monkeypatch.setattr(page, "_sticker", sticker)
    monkeypatch.setattr(page, "_buy", buy)
    monkeypatch.setattr(page, "_close", AsyncMock())
    monkeypatch.setattr(page_module, "plan_purchase", plan_purchase)

    result = anyio.run(
        lambda: page.cycle(AlbumConfig(trade_duplicates=True), combined=False, early=False, initial=True)
    )

    assert result is purchased
    assert plan_phases == ["production", "production", "production", "surplus", "surplus"]
    assert [snapshot.phase for snapshot in snapshots] == ["starting", "album"] + ["album"] * 5
    assert snapshots[0].album_status == "pending"
    assert snapshots[1].album is None
    assert snapshots[2].album_status == "active"

    first = snapshots[2].album
    assert first is not None
    assert first.packs == 1
    assert first.placed == first.copies == 0
    assert first.rarity == (0, 0, 0, 0)
    assert first.holds == first.taps == first.opened == first.pasted == first.trades == first.spent == 0
    assert first.observed_at == initial.time

    opened = snapshots[3].album
    assert opened is not None
    assert opened.opened == 1
    assert opened.packs == 0

    pasted_progress = snapshots[4].album
    assert pasted_progress is not None
    assert pasted_progress.pasted == 1
    assert pasted_progress.placed == 1
    assert pasted_progress.rarity == (1, 0, 0, 0)

    traded_progress = snapshots[5].album
    assert traded_progress is not None
    assert traded_progress.trades == 1
    assert traded_progress.pasted == 1
    assert traded_progress.placed == 1

    bought = snapshots[6].album
    assert bought is not None
    assert bought.spent == 20
    assert bought.upgrades == ("cell",)
    assert bought.capacity == 115
    assert bought.gold == 80
    assert bought.observed_at == purchased.time
    # Queued snapshots must not retain mutable state.
    assert first.packs == 1
    assert first.opened == 0
    assert opened.spent == 0


def test_album_page_completion_resets_book_and_increments_copies(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    tracker.starting()
    tracker.begin_album()
    page = object.__new__(AlbumPage)
    page.progress = tracker

    base = int((START + timedelta(days=2)).timestamp() * 1000)
    all_stickers = [sticker for group in RARITY_STICKERS for sticker in group]
    missing = "ghost"
    initial = album_state(
        base, placed=tuple(sticker for sticker in all_stickers if sticker != missing), stock={missing: 1}
    )
    completed = album_state(base + 1, copies=1, stock={})

    async def open_album() -> AlbumResponse:
        return initial

    async def paste(_player: Player, *, trade: bool) -> AlbumResponse | None:
        assert not trade
        return completed

    phases: list[str] = []
    orders = iter([None, None])

    def plan_purchase(_config: AlbumConfig, _state: AlbumResponse, phase: str) -> Purchase | None:
        phases.append(phase)
        return next(orders)

    monkeypatch.setattr(page, "open", open_album)
    monkeypatch.setattr(page, "_sticker", paste)
    monkeypatch.setattr(page, "_close", AsyncMock())
    monkeypatch.setattr(page_module, "plan_purchase", plan_purchase)

    result = anyio.run(lambda: page.cycle(AlbumConfig(), combined=False, early=False, initial=True))

    assert result is completed
    assert phases == ["reset", "surplus"]
    before, after = snapshots[2].album, snapshots[-1].album
    assert before is not None
    assert after is not None
    assert before.placed == 49
    assert before.rarity == (19, 15, 10, 5)
    assert before.copies == 0
    assert after.placed == 0
    assert after.rarity == (0, 0, 0, 0)
    assert after.copies == 1
    assert after.pasted == 1
    assert after.packs == 0


def test_balanced_drains_each_refill_before_first_album_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    page = object.__new__(AlbumPage)
    page.progress = None
    config = AlbumConfig.model_validate({"auto_purchase": {"type": "balanced"}})
    initial = album_state(
        int((START + timedelta(days=1)).timestamp() * 1000),
        energy=20,
        gold=700,
        placed=tuple(s for group in RARITY_STICKERS for s in group if s != "gift"),
        stock={"gift": 1},
        upgrades=["tools", "luck", "coins", *(["cell"] * 22)],
        mice=2,
    )
    initial.day = 2
    orders: list[Purchase] = []
    holds: list[int] = []

    async def open_album() -> AlbumResponse:
        return initial

    def update(player: Player, **changes: object) -> AlbumResponse:
        return initial.model_copy(update={"me": player.model_copy(update=changes)})

    async def hold(player: Player) -> AlbumResponse:
        holds.append(player.energy)
        return update(player, energy=0, clicks=player.clicks + player.energy, gold=player.gold + 3 * player.energy)

    async def buy(player: Player, order: Purchase) -> AlbumResponse:
        assert player.energy == 0
        orders.append(order)
        if player.copies:
            assert order.item == "packs"
            return update(player, gold=player.gold - order.price)
        assert order.item == "cell"
        return update(player, energy=15, gold=player.gold - order.price, upgrades=[*player.upgrades, "cell"])

    async def paste(player: Player, *, trade: bool) -> AlbumResponse:
        assert not trade
        assert player.energy == 0
        assert player.gold == 60
        return update(player, copies=1, placed=set(), stock={}, gold=0, energy=player.capacity)

    monkeypatch.setattr(page, "open", open_album)
    monkeypatch.setattr(page, "_hold", hold)
    monkeypatch.setattr(page, "_buy", buy)
    monkeypatch.setattr(page, "_close", AsyncMock())
    monkeypatch.setattr(page, "_sticker", paste)
    result = anyio.run(lambda: page.cycle(config, combined=False, early=False, initial=False))
    assert holds == [20, *([15] * 7), 535]
    assert [order.price for order in orders if order.item == "cell"] == [130, 135, 140, 145, 150, 155, 160]
    assert orders[7] == Purchase(item="packs", count=10, price=1000)
    assert result.me is not None
    assert result.me.copies == 1
    assert result.me.gold == 5


def test_album_page_reports_non_member(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    tracker.starting()
    tracker.begin_album()
    page = object.__new__(AlbumPage)
    page.progress = tracker
    empty = AlbumResponse.model_validate({"now": int(START.timestamp() * 1000), "me": None})

    async def open_album() -> AlbumResponse:
        return empty

    monkeypatch.setattr(page, "open", open_album)

    result = anyio.run(lambda: page.cycle(AlbumConfig(), combined=False, early=False, initial=True))

    assert result is empty
    assert snapshots[-1].phase == "album"
    assert snapshots[-1].album_status == "not_joined"
    assert snapshots[-1].album is None


@pytest.mark.parametrize("outcome", ["member", "joined", "recovered", "unconfirmed"])
def test_auto_join_submits_at_most_once(monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    member = album_state(int(START.timestamp() * 1000), gold=25)
    empty = member.model_copy(update={"me": None})
    browser = Mock()
    browser.locator.return_value.locator.return_value.click = AsyncMock()
    browser.locator.return_value.wait_for = AsyncMock()
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    tracker.begin_album()
    page = AlbumPage(browser, tracker, context=Mock())
    initial = member if outcome == "member" else empty
    refreshed = empty if outcome == "unconfirmed" else member
    monkeypatch.setattr(page, "open", AsyncMock(side_effect=[initial, refreshed]))
    submit = AsyncMock(return_value=member)
    if outcome in ("recovered", "unconfirmed"):
        submit.side_effect = RuntimeError("Lost join response")
    monkeypatch.setattr(page, "_click", submit)

    async def run() -> AlbumResponse:
        return await page.cycle(AlbumConfig(auto_join=True), combined=False, early=False, initial=True)

    if outcome == "unconfirmed":
        with pytest.raises(RuntimeError, match="Lost join response"):
            anyio.run(run)
        assert snapshots[-1].album_status == "not_joined"
    else:
        assert anyio.run(run) is member
        assert snapshots[-1].album_status == "active"
        assert snapshots[-1].album == build_album_progress(member)
    if outcome == "member":
        submit.assert_not_awaited()
        assert all(snapshot.album_status != "not_joined" for snapshot in snapshots)
    else:
        submit.assert_awaited_once_with(browser.locator.return_value, "join")
        assert snapshots[1].album_status == "not_joined"


@pytest.mark.parametrize("outcome", ["same", "switched", "lost_on_refresh", "lost_on_pack"])
def test_album_cycle_keeps_one_verified_member(monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    stamp = int(START.timestamp() * 1000)
    initial = album_state(stamp, clicks=100, packs=int(outcome == "lost_on_pack"))
    assert initial.me is not None
    if outcome != "lost_on_pack":
        initial.me.fever_energy = 1
    refreshed = album_state(stamp + 1000, clicks=20 if outcome == "switched" else 100, gold=42)
    if outcome.startswith("lost"):
        refreshed.me = None
    responses = iter([initial, refreshed])
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    user = SimpleNamespace(identifier="one", credentials=WplaceCredentials.model_validate({"token": "test"}))
    context = UserContext(cast("Any", user))
    context.on_login = tracker.confirm_identity
    identities = [SimpleNamespace(id=123), SimpleNamespace(id=456 if outcome == "switched" else 123)]
    monkeypatch.setattr(context, "_parse_user_info", Mock(side_effect=identities))
    monkeypatch.setattr(task, "datetime", SimpleNamespace(now=lambda _zone: START))
    browser = Mock(goto=AsyncMock())
    browser.context.cookies = AsyncMock(return_value=[])
    button = browser.locator.return_value
    button.click = AsyncMock()
    button.wait_for = AsyncMock()
    monitor = AsyncMock()
    monitor.evaluate.return_value = "empty"
    button.evaluate_handle = AsyncMock(return_value=monitor)

    @asynccontextmanager
    async def expect(url: object, **_kwargs: object) -> AsyncGenerator[SimpleNamespace]:
        pending = SimpleNamespace()
        yield pending
        body = b"{}" if url == f"{page_module.BACKEND}/me" else response_body(next(responses))
        pending.value = AsyncMock(return_value=Mock(status=200, body=AsyncMock(return_value=body)))()

    @asynccontextmanager
    async def new_page(**_kwargs: object) -> AsyncGenerator[Mock]:
        yield browser

    browser.expect_response.side_effect = expect
    monkeypatch.setattr(context, "new_page", new_page)

    async def run() -> None:
        await task.run_cycle(context, AlbumConfig(), combined=True, initial=True, once=True, progress=tracker)

    if outcome == "same":
        anyio.run(run)
        assert snapshots[-1].album_cycle_completed
        assert snapshots[-1].album == build_album_progress(refreshed, user_id=123)
        return
    message = "Account changed" if outcome == "switched" else "Album membership lost"
    with pytest.raises(RuntimeError, match=message):
        anyio.run(run)
    assert not any(snapshot.album_cycle_completed for snapshot in snapshots)
    assert snapshots[-2].album == build_album_progress(initial, user_id=123)
    assert snapshots[-1].album is None
    if outcome == "switched":
        assert snapshots[-1].album_user_id == 456
        button.click.assert_awaited_once()
    else:
        assert snapshots[-1].album_status == "not_joined"


@pytest.mark.parametrize("operation", ["login", "album", "pack", "join", "unconfirmed"])
def test_album_response_body_timeout(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    member = album_state(int(START.timestamp() * 1000))
    browser = Mock()
    browser.goto = AsyncMock()
    button = browser.locator.return_value
    button.locator.return_value = button
    button.click = AsyncMock()
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    tracker.begin_album()
    user = SimpleNamespace(identifier="one", credentials=WplaceCredentials.model_validate({"token": "test"}))
    context = UserContext(cast("Any", user))
    context.on_login = tracker.confirm_identity
    monkeypatch.setattr(context, "_parse_user_info", Mock(return_value=SimpleNamespace(id=123)))
    browser.context.cookies = AsyncMock(return_value=[])
    page = AlbumPage(browser, tracker, context=context)
    monkeypatch.setattr(page_module, "_BODY_TIMEOUT", 0)

    async def stalled() -> bytes:
        await anyio.lowlevel.checkpoint()
        raise AssertionError("Body read was not cancelled")

    body = AsyncMock(side_effect=stalled)

    @asynccontextmanager
    async def expect(url: object, **_kwargs: object) -> AsyncGenerator[SimpleNamespace]:
        response = Mock(status=200, body=body)
        if operation == "album" and url == f"{page_module.BACKEND}/me":
            response.body = AsyncMock(return_value=b"{}")
        pending = SimpleNamespace()
        yield pending
        pending.value = AsyncMock(return_value=response)()

    browser.expect_response.side_effect = expect
    if operation in ("login", "album"):
        with pytest.raises(TimeoutError):
            anyio.run(page.open)
        assert button.click.await_count == int(operation == "album")
        assert snapshots[-1].album_user_id == (123 if operation == "album" else None)
        assert snapshots[-1].album is None
        assert not snapshots[-1].album_cycle_completed
    elif operation == "pack":
        assert member.me is not None
        with pytest.raises(TimeoutError):
            anyio.run(page._pack, member.me)
        button.click.assert_awaited_once()
    else:
        refreshed = member if operation == "join" else member.model_copy(update={"me": None})
        load = AsyncMock(return_value=refreshed)
        monkeypatch.setattr(page, "open", load)
        if operation == "join":
            assert anyio.run(page._join) is member
        else:
            with pytest.raises(TimeoutError):
                anyio.run(page._join)
        load.assert_awaited_once()
        assert button.click.await_count == 2  # Settle and submit once each.
    body.assert_awaited_once()


class _FakeLocator:
    def __init__(self, monitor: AsyncMock) -> None:
        self.monitor = monitor

    async def evaluate_handle(self, _script: str) -> AsyncMock:
        return self.monitor

    async def hover(self) -> None:
        pass


class _FakeResponse:
    def __init__(self, state: AlbumResponse) -> None:
        self.status = 200
        self.url = "https://backend.wplace.live/album/clicks"
        self.request = Mock(method="POST", url=self.url, post_data_buffer=None)
        self._body = response_body(state)

    async def body(self) -> bytes:
        return self._body


class _FakeMouse:
    def __init__(self, page: _FakeHoldPage) -> None:
        self.page = page
        self.up_count = 0

    async def down(self) -> None:
        self.page.emit_response()

    async def up(self) -> None:
        self.up_count += 1


class _FakeHoldPage:
    def __init__(self, responses: list[AlbumResponse]) -> None:
        self.responses = [_FakeResponse(state) for state in responses]
        self.mouse = _FakeMouse(self)
        self.handlers: dict[str, Any] = {}
        self.monitor = AsyncMock()
        self.monitor.evaluate.side_effect = self.evaluate

    def locator(self, _selector: str) -> _FakeLocator:
        return _FakeLocator(self.monitor)

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    def remove_listener(self, event: str, handler: Any) -> None:
        assert self.handlers.pop(event) == handler

    def is_closed(self) -> bool:
        return False

    def evaluate(self, script: str) -> str:
        if "status" in script:
            self.emit_response()
        return ""

    def emit_response(self) -> None:
        response = self.responses.pop(0)
        self.handlers["request"](response.request)
        self.handlers["response"](response)


def test_house_batch_losing_membership_invalidates_live_progress() -> None:
    stamp = int(START.timestamp() * 1000)
    initial = album_state(stamp, energy=2)
    assert initial.me is not None
    browser = _FakeHoldPage([AlbumResponse(now=stamp + 1, me=None)])
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    tracker.begin_album()
    tracker.observe_album(initial)
    page = AlbumPage(cast("Any", browser), tracker, context=Mock())
    with pytest.raises(RuntimeError, match="Album membership lost"):
        anyio.run(page._hold, initial.me)
    assert snapshots[-1].album_status == "not_joined"
    assert snapshots[-1].album is None
    assert browser.mouse.up_count == 1
    assert not browser.handlers


def test_interrupted_hold_resumes_without_losing_progress() -> None:
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    tracker.begin_album()
    base = int(START.timestamp() * 1000)
    first = album_state(base, energy=3).me
    assert first is not None
    browser = _FakeHoldPage([album_state(base, energy=2, clicks=1), album_state(base, clicks=3)])
    browser.monitor.evaluate.side_effect = ["blur", None]
    page = AlbumPage(cast("Any", browser), progress=tracker, context=Mock())
    page._cycle = _Cycle(initial_clicks=0)
    anyio.run(page._hold, first)
    assert browser.mouse.up_count == 2
    assert not browser.handlers
    browser.monitor.dispose.assert_awaited_once()
    assert [s.album.taps for s in snapshots if s.album and s.album.taps] == [1, 3]


@pytest.mark.parametrize(("fever", "delay"), [(False, 4), (True, 3)])
def test_stalled_hold_limits_represses(monkeypatch: pytest.MonkeyPatch, *, fever: bool, delay: int) -> None:
    browser = _FakeHoldPage([])
    browser.monitor.evaluate.side_effect = None
    browser.monitor.evaluate.return_value = ""
    monkeypatch.setattr(browser, "emit_response", lambda: None)
    start = album_state(1, energy=int(not fever)).me
    assert start is not None
    start.fever_energy = int(fever)
    now = 0.0

    async def advance(seconds: float) -> None:
        nonlocal now
        now = round(now + seconds, 2)

    monkeypatch.setattr(page_module.anyio, "sleep", advance)
    monkeypatch.setattr(page_module.anyio, "current_time", lambda: now)
    with pytest.raises(RuntimeError, match="after 3 recoveries"):
        anyio.run(AlbumPage(cast("Any", browser), context=Mock())._hold, start)
    assert now == 4 * delay
    assert browser.mouse.up_count == 4
    assert not browser.handlers


@pytest.mark.parametrize("outcome", ["confirmed", "failed", "tail"])
def test_interrupted_hold_waits_for_inflight_clicks(outcome: str) -> None:
    start = album_state(1, energy=2).me
    assert start is not None
    browser = _FakeHoldPage([album_state(2, clicks=2)])
    response = browser.responses[0]

    async def press() -> None:
        browser.handlers["request"](response.request)

    async def release() -> None:
        browser.mouse.up_count += 1
        if outcome == "failed":
            browser.handlers["requestfailed"](response.request)
        else:
            browser.handlers["response"](response)

    browser.mouse.down = AsyncMock(side_effect=press)
    browser.mouse.up = AsyncMock(side_effect=release)
    browser.monitor.evaluate.side_effect = ["empty" if outcome == "tail" else "blur", None]
    page = AlbumPage(cast("Any", browser), context=Mock())
    if outcome == "failed":
        with pytest.raises(RuntimeError, match="Unconfirmed house clicks"):
            anyio.run(page._hold, start)
    else:
        result = anyio.run(page._hold, start)
        assert result.me is not None
        assert result.me.clicks == 2
    browser.mouse.down.assert_awaited_once()
    assert browser.mouse.up_count == 1
    assert not browser.handlers


@pytest.mark.parametrize("outcome", ["queued", "race", "tail", "failed"])
def test_zero_energy_fever_expiry(monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    stamp = int(START.timestamp() * 1000)
    initial = album_state(stamp)
    assert initial.me is not None
    initial.me.fever_energy = 3
    initial.me.fever_until = stamp + 1
    refreshed = album_state(stamp + 2, gold=5)
    browser = _FakeHoldPage([album_state(stamp + 2, clicks=1)])
    browser.mouse.down = AsyncMock()
    browser.monitor.evaluate.side_effect = ["empty", None] if outcome == "queued" else ["", "empty", None]
    snapshots: list[UserRunSnapshot] = []
    page = AlbumPage(cast("Any", browser), ProgressTracker("one", snapshots.append, album=True), context=Mock())
    load = AsyncMock(side_effect=[initial, refreshed])
    monkeypatch.setattr(page, "open", load)
    now = 0.0

    async def advance(seconds: float) -> None:
        nonlocal now
        now += seconds
        if outcome in ("tail", "failed") and now >= 2:
            response = browser.responses.pop()
            browser.handlers["request"](response.request)
            if outcome == "failed":
                browser.handlers["requestfailed"](response.request)
            else:
                browser.handlers["response"](response)

    monkeypatch.setattr(page_module.anyio, "sleep", advance)
    monkeypatch.setattr(page_module.anyio, "current_time", lambda: now)

    async def run() -> AlbumResponse:
        return await page.cycle(AlbumConfig(), combined=False, early=False, initial=True)

    if outcome == "failed":
        with pytest.raises(RuntimeError, match="Unconfirmed house clicks"):
            anyio.run(run)
    else:
        result = anyio.run(run)
        progress = snapshots[-1].album
        assert progress is not None
        if outcome == "tail":
            assert progress.taps == 1
        else:
            assert result is refreshed
            assert progress.gold == 5
            assert progress.taps == 0
            assert progress.holds == int(outcome != "queued")
    assert load.await_count == (1 if outcome in ("tail", "failed") else 2)
    assert browser.mouse.down.await_count == browser.mouse.up_count == int(outcome != "queued")
    assert not browser.handlers


def test_cancelled_hold_releases_mouse_and_removes_observers() -> None:
    browser = _FakeHoldPage([])
    start = album_state(1, energy=1).me
    assert start is not None

    async def interrupt() -> None:
        with anyio.CancelScope() as scope:

            async def down() -> None:
                scope.cancel()
                await anyio.lowlevel.checkpoint()

            browser.mouse.down = AsyncMock(side_effect=down)
            await AlbumPage(cast("Any", browser), context=Mock())._hold(start)
        assert scope.cancelled_caught

    anyio.run(interrupt)
    assert browser.mouse.up_count == 1
    assert not browser.handlers
    browser.monitor.dispose.assert_awaited_once()


def test_album_hold_emits_each_batch_without_mutating_previous_snapshots(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    tracker.starting()
    tracker.begin_album()
    base = int((START + timedelta(days=2)).timestamp() * 1000)
    fake_page = _FakeHoldPage(
        [
            album_state(base + 1, energy=1, clicks=1),
            album_state(base + 2, energy=0, clicks=2),
        ]
    )
    page = AlbumPage(cast("Any", fake_page), progress=tracker, context=Mock())
    page._cycle = _Cycle(initial_clicks=0)
    player = Player(
        energy=2,
        gold=0,
        bar=0,
        clicks=0,
        packs=0,
        copies=0,
        placed=set(),
        stock={},
        upgrades=[],
    )

    async def skip_sleep(_delay: float) -> None:
        await anyio.lowlevel.checkpoint()

    monkeypatch.setattr(page_module.anyio, "sleep", skip_sleep)

    result = anyio.run(lambda: page._hold(player))

    assert result.me is not None
    assert result.me.energy == 0
    assert fake_page.mouse.up_count == 1
    assert [snapshot.phase for snapshot in snapshots] == ["starting", "album", "album", "album"]
    first, second = snapshots[2].album, snapshots[3].album
    assert first is not None
    assert second is not None
    assert (first.energy, first.clicks, first.taps) == (1, 1, 1)
    assert (second.energy, second.clicks, second.taps) == (0, 2, 2)
    assert first.holds == second.holds == 1
    assert first.observed_at < second.observed_at
    assert first.energy == 1


def test_cycle_counts_automatic_opens_and_placements_across_books(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshots: list[UserRunSnapshot] = []
    stamp = int((START + timedelta(days=2)).timestamp() * 1000)
    stickers = tuple(s for group in RARITY_STICKERS for s in group)
    initial = album_state(stamp, copies=2, energy=1, placed=stickers[:46])
    held = album_state(stamp + 1, copies=2, clicks=1, gold=100, placed=stickers[:49])
    held.result = {"opens": [{"stickers": [{"new": False}, {"new": True}, {"new": False}]}]}
    bought = album_state(stamp + 2, copies=3, clicks=1, placed=("gift",))
    bought.result = {"opens": [{"albums": 1}]}
    page = AlbumPage(
        cast("Any", _FakeHoldPage([held])), ProgressTracker("one", snapshots.append, album=True), context=Mock()
    )
    monkeypatch.setattr(page, "open", AsyncMock(return_value=initial))
    monkeypatch.setattr(page, "_buy", AsyncMock(return_value=bought))
    monkeypatch.setattr(page, "_close", AsyncMock())
    order = Purchase(item="packs", price=100)
    monkeypatch.setattr(
        page_module, "plan_purchase", lambda _config, state, _phase: order if state.now == held.now else None
    )
    anyio.run(lambda: page.cycle(AlbumConfig(), combined=False, early=False, initial=True))
    after_hold, final = snapshots[-2].album, snapshots[-1].album
    assert after_hold is not None
    assert (after_hold.opened, after_hold.pasted, after_hold.trades) == (1, 3, 0)
    assert final is not None
    assert (final.opened, final.pasted, final.trades, final.spent) == (2, 5, 0, 100)


@pytest.mark.parametrize(("gold", "price", "opened"), [(600, 100, 1), (1001, 1000, 1), (1001, 1000, 9)])
def test_verified_pack_reset_spends_only_price_and_uses_refill(
    monkeypatch: pytest.MonkeyPatch, gold: int, price: int, opened: int
) -> None:
    snapshots: list[UserRunSnapshot] = []
    stamp = int((START + timedelta(days=2)).timestamp() * 1000)
    stickers = tuple(s for group in RARITY_STICKERS for s in group)
    initial = album_state(
        stamp,
        copies=1,
        gold=gold,
        placed=stickers[:-1],
        mice=2,
        upgrades=["tools", "luck", "cell", "coins", "recharge"],
    )
    initial.day = 3
    bought = album_state(stamp + 1, copies=2, energy=115)
    bought.result = {"opens": [{} for _ in range(opened - 1)] + [{"albums": 1}]}
    drained = album_state(stamp + 2, copies=2, clicks=115, gold=345)
    page = AlbumPage(Mock(), ProgressTracker("one", snapshots.append, album=True), context=Mock())
    monkeypatch.setattr(page, "open", AsyncMock(return_value=initial))
    monkeypatch.setattr(page, "_hold", AsyncMock(return_value=drained))

    async def buy(player: Player, order: Purchase) -> AlbumResponse:
        assert order.item == "packs"
        order.verify(player, bought)
        return bought

    monkeypatch.setattr(page, "_buy", buy)
    monkeypatch.setattr(page, "_close", AsyncMock())
    config = AlbumConfig.model_validate({"auto_purchase": {"type": "packs"}})
    result = anyio.run(lambda: page.cycle(config, combined=False, early=False, initial=False))
    assert result is drained
    progress = snapshots[-1].album
    assert progress is not None
    assert (progress.spent, progress.opened, progress.pasted) == (price, opened, 1)


@pytest.mark.parametrize(("placed", "minimum"), [(40, 1500), (44, 1500), (45, 1000), (47, 1000), (48, 500), (49, 500)])
def test_liquidation_uses_spendable_gold_and_stays_in_one_book(placed: int, minimum: int) -> None:
    config = AlbumConfig.model_validate({"auto_purchase": {"type": "balanced", "retain_gold": 50}})
    policy = config.auto_purchase
    assert isinstance(policy, Balanced)
    cycle = _Cycle(initial_clicks=0, balanced=policy)
    state = album_state(
        int(START.timestamp() * 1000), copies=1, gold=minimum + 49, placed=tuple(STICKER_RARITY)[:placed]
    )
    state.day = 1
    assert state.me is not None
    assert not cycle.liquidating(state)
    state.me.gold += 1
    state.me.copies = 0
    assert not cycle.liquidating(state)
    state.me.copies = 1
    assert cycle.liquidating(state)
    state.me.gold = 150
    assert cycle.liquidating(state)
    state.me.copies += 1
    assert not cycle.liquidating(state)
    state.me.gold = minimum + 50
    assert cycle.liquidating(state)
    state.me.gold = 149
    assert not cycle.liquidating(state)
    state.me.gold = 150
    assert not cycle.liquidating(state)


@pytest.mark.parametrize("kind", [None, "packs", "capacity", "balanced"])
def test_hold_does_not_pause_outside_late_balanced_books(kind: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    options = {"type": kind, "target_max": 400} if kind == "capacity" else {"type": kind}
    config = AlbumConfig.model_validate({"auto_purchase": options if kind else None})
    stamp = int(START.timestamp() * 1000)
    placed = tuple(STICKER_RARITY)[: 39 if kind == "balanced" else 49]
    initial = album_state(stamp, energy=2, copies=1)
    batch = album_state(stamp, energy=1, gold=2000, clicks=1, copies=1, placed=placed)
    batch.day = 1
    final = album_state(stamp, clicks=2, copies=2)
    browser = _FakeHoldPage([batch, final])
    page = AlbumPage(cast("Any", browser), context=Mock())
    monkeypatch.setattr(page, "open", AsyncMock(return_value=initial))
    result = anyio.run(lambda: page.cycle(config, combined=False, early=False, initial=True))
    assert result == final
    assert browser.mouse.up_count == 1


def test_balanced_respects_pack_cost_with_one_sticker_left(monkeypatch: pytest.MonkeyPatch) -> None:
    stamp = int((START + timedelta(days=1)).timestamp() * 1000)
    initial = album_state(
        stamp,
        copies=1,
        gold=600,
        mice=2,
        upgrades=["tools", "luck", "coins", *(["cell"] * 20)],
        placed=tuple(s for group in RARITY_STICKERS for s in group if s != "ghost"),
    )
    initial.day = 2
    page = AlbumPage(Mock(), context=Mock())
    monkeypatch.setattr(page, "open", AsyncMock(return_value=initial))
    prices: list[int] = []

    async def buy(player: Player, order: Purchase) -> AlbumResponse:
        prices.append(order.price)
        if order.item == "packs":
            assert player.energy == 45
            return initial.model_copy(update={"me": player.model_copy(update={"gold": player.gold - order.price})})
        assert order.item == "cell"
        updated = player.model_copy(
            update={
                "gold": player.gold - order.price,
                "energy": player.energy + 15,
                "upgrades": [*player.upgrades, "cell"],
            }
        )
        return initial.model_copy(update={"me": updated})

    async def hold(player: Player) -> AlbumResponse:
        assert (player.capacity, player.energy, player.gold) == (445, 45, 25)
        return album_state(stamp + 1, copies=2, clicks=45)

    monkeypatch.setattr(page, "_buy", buy)
    monkeypatch.setattr(page, "_close", AsyncMock())
    monkeypatch.setattr(page, "_hold", hold)
    config = AlbumConfig.model_validate({"auto_purchase": {"type": "balanced"}})
    anyio.run(lambda: page.cycle(config, combined=False, early=False, initial=True))
    assert prices == [120, 125, 130, 100, 100]


@pytest.mark.parametrize("operation", ["pack", "paste", "trade", "buy"])
@pytest.mark.parametrize("cancel", [False, True])
def test_verified_operation_survives_dialog_failure(
    monkeypatch: pytest.MonkeyPatch, operation: str, *, cancel: bool
) -> None:
    stamp = int(START.timestamp() * 1000)
    before = album_state(stamp, gold=100)
    after = album_state(stamp + 1, gold=100)
    assert before.me is not None
    assert after.me is not None
    if operation == "pack":
        before.me.packs = 1
    elif operation == "paste":
        before.me.stock = {"ball": 1}
        after.me.placed = {"ball"}
    elif operation == "trade":
        before.me.stock = {"ball": 2}
        before.me.placed = after.me.placed = {"ball"}
    else:
        before.me.copies = after.me.copies = 1
        after.me.gold = 0
        after.me.placed = {"ball"}
        after.result = {"opens": [{}]}
    snapshots: list[UserRunSnapshot] = []
    browser = Mock()
    button = browser.locator.return_value
    button.first = button.locator.return_value = button
    button.click = AsyncMock()
    button.wait_for = AsyncMock()
    button.count = AsyncMock(return_value=1)
    button.get_attribute = AsyncMock(return_value="exchange:ball" if operation == "trade" else "paste:ball")
    button.is_enabled = AsyncMock(return_value=True)
    button.inner_text = AsyncMock(return_value="100")
    page = AlbumPage(browser, ProgressTracker("one", snapshots.append, album=True), context=Mock())
    monkeypatch.setattr(page, "open", AsyncMock(return_value=before))
    submit = AsyncMock(return_value=after)
    monkeypatch.setattr(page, "_click", submit)
    order = Purchase(item="packs", price=100) if operation == "buy" else None
    monkeypatch.setattr(page_module, "plan_purchase", Mock(return_value=order))

    async def run() -> None:
        with anyio.CancelScope() as scope:

            async def close(*, opening: bool = False) -> None:
                assert opening == (operation in ("pack", "buy"))
                if cancel:
                    scope.cancel()
                    await anyio.lowlevel.checkpoint()
                raise TimeoutError

            monkeypatch.setattr(page, "_close", close)
            await page.cycle(AlbumConfig(trade_duplicates=True), combined=False, early=False, initial=True)
        assert scope.cancelled_caught

    if cancel:
        anyio.run(run)
    else:
        with pytest.raises(TimeoutError):
            anyio.run(run)
    submit.assert_awaited_once()
    progress = snapshots[-1].album
    assert progress is not None
    assert progress.observed_at == after.time
    assert (progress.opened, progress.pasted, progress.trades, progress.spent) == {
        "pack": (1, 0, 0, 0),
        "paste": (0, 1, 0, 0),
        "trade": (0, 0, 1, 0),
        "buy": (1, 1, 0, 100),
    }[operation]


@pytest.mark.parametrize("mode", ["once", "continuous", "combined", "not_joined"])
def test_task_cycle_marks_album_phase_and_publishes_observed_state(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    tracker.starting()
    fixed = START + timedelta(days=1)
    stamp = int(fixed.timestamp() * 1000)
    state = album_state(stamp, energy=5)
    assert state.me is not None
    state.me.charge_at = stamp - 12_500
    if mode == "not_joined":
        state.me = None
    monkeypatch.setattr(task, "datetime", SimpleNamespace(now=lambda _zone: fixed))
    monkeypatch.setattr(task, "time", SimpleNamespace(monotonic=lambda: 100.0))

    @asynccontextmanager
    async def new_page(*, close_others: bool = False) -> AsyncGenerator[SimpleNamespace]:
        assert close_others is False
        yield SimpleNamespace(locator=lambda _selector: object())
        assert not any(snapshot.album_cycle_completed for snapshot in snapshots)

    context = SimpleNamespace(new_page=new_page)

    async def cycle(
        self: AlbumPage, _config: AlbumConfig, *, combined: bool, early: bool, initial: bool
    ) -> AlbumResponse:
        assert initial
        assert self.progress is tracker
        assert combined is (mode == "combined")
        assert early is False
        tracker.confirm_identity(123)
        if state.me is None:
            tracker.not_joined()
        else:
            tracker.observe_album(state, holds=1, taps=2, opened=1, pasted=1, trades=1, spent=20)
        return state

    monkeypatch.setattr(AlbumPage, "cycle", cycle)

    window = anyio.run(
        lambda: task.run_cycle(
            cast("Any", context),
            AlbumConfig(min_energy=10),
            combined=mode == "combined",
            initial=True,
            once=mode == "once",
            progress=tracker,
        )
    )

    if mode == "combined":
        assert window == AlbumWindow(eligible_at=100, preferred_at=387.5, latest_at=5487.5)
    elif mode == "continuous":
        assert window == AlbumWindow(eligible_at=400, preferred_at=400, latest_at=400)
    else:
        assert window is None
    completed = snapshots[-1]
    assert completed.phase == "album"
    assert completed.album_cycle_completed
    assert completed.album_user_id == 123
    assert completed.album == snapshots[-2].album
    assert snapshots[1].album is None
    if mode == "not_joined":
        assert completed.album_status == "not_joined"
        assert completed.album is None
    else:
        assert completed.album_status == "active"
        assert completed.album == build_album_progress(
            state, user_id=123, holds=1, taps=2, opened=1, pasted=1, trades=1, spent=20
        )
        assert completed.album is not None
        assert completed.album.user_id == 123
        assert completed.album.charge_at == stamp - 12_500
        assert completed.album.observed_at == fixed
    if window is not None:
        tracker.waiting(paint_at=None, album_window=window)
        tracker.begin_album()
        assert snapshots[-1].album is None
        assert snapshots[-1].album_user_id is None
        assert snapshots[-1].album_status == "pending"
    tracker.finish()
    assert [snapshot for snapshot in snapshots if snapshot.album_cycle_completed] == [completed]


@pytest.mark.parametrize("failure", ["cycle", "cleanup", "cancel"])
def test_incomplete_album_cycle_never_marks_live_observations(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    state = album_state(int(START.timestamp() * 1000), gold=25)
    monkeypatch.setattr(task, "datetime", SimpleNamespace(now=lambda _zone: START))

    async def cycle(*_args: object, **_kwargs: object) -> AlbumResponse:
        tracker.confirm_identity(123)
        tracker.observe_album(state, opened=1)
        if failure == "cycle":
            raise TimeoutError("cycle")
        return state

    monkeypatch.setattr(AlbumPage, "cycle", cycle)

    async def run() -> None:
        with anyio.CancelScope() as scope:

            @asynccontextmanager
            async def new_page(**_kwargs: bool) -> AsyncGenerator[Mock]:
                yield Mock()
                if failure == "cleanup":
                    raise TimeoutError("cleanup")
                scope.cancel()

            await task.run_cycle(Mock(new_page=new_page), AlbumConfig(), combined=False, initial=True, progress=tracker)
        assert scope.cancelled_caught

    if failure == "cancel":
        anyio.run(run)
        tracker.stopped()
    else:
        with pytest.raises(TimeoutError, match=failure):
            anyio.run(run)
        tracker.error(album=True)
    assert snapshots[-1].album_user_id == 123
    assert snapshots[-1].album is not None
    assert snapshots[-1].album.opened == 1
    assert not any(snapshot.album_cycle_completed for snapshot in snapshots)


def test_standalone_album_emits_waiting_error_and_calls_user_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots: list[UserRunSnapshot] = []
    failures: list[str] = []
    user = SimpleNamespace(identifier="one")
    fixed = START + timedelta(days=1)
    stamp = int(fixed.timestamp() * 1000)
    state = album_state(stamp, energy=5)
    window = AlbumWindow(eligible_at=100, preferred_at=100, latest_at=100)

    @asynccontextmanager
    async def create(_user: Any) -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace()

    calls = 0

    async def run_cycle(
        _context: SimpleNamespace,
        _config: AlbumConfig,
        *,
        combined: bool,
        initial: bool,
        once: bool,
        progress: ProgressTracker,
    ) -> AlbumWindow | None:
        nonlocal calls
        assert combined is False
        assert once is False
        assert initial is (calls == 0)
        assert isinstance(progress, ProgressTracker)
        progress.begin_album()
        calls += 1
        if calls == 1:
            progress.observe_album(state, holds=1, taps=2)
            return window
        raise RuntimeError("unconfirmed purchase")

    @asynccontextmanager
    async def playwright_context() -> AsyncGenerator[None]:
        yield None

    monkeypatch.setattr(album_runner, "datetime", SimpleNamespace(now=lambda _zone: fixed))
    monkeypatch.setattr(UsersConfig, "load", lambda: SimpleNamespace(users=[user]))
    monkeypatch.setattr(UserContext, "create", create)
    monkeypatch.setattr(album_runner, "run_cycle", run_cycle)
    monkeypatch.setattr(album_runner, "create_playwright_context", playwright_context)

    result = anyio.run(
        lambda: album_runner.run_album(
            AlbumConfig(), once=False, on_progress=snapshots.append, on_user_failed=failures.append
        )
    )

    assert result is False
    assert failures == ["one"]
    assert [snapshot.phase for snapshot in snapshots] == ["starting", "album", "album", "waiting", "album", "error"]
    waiting = snapshots[3]
    assert waiting.album_window == window
    assert waiting.paint_at is None
    assert waiting.album_status == "active"
    assert waiting.album is not None
    assert waiting.album.holds == 1
    error = snapshots[-1]
    assert error.album_status == "error"
    assert error.paint_at is None
    assert error.album is None
    for snapshot in snapshots:
        assert snapshot.paint_at is None or isfinite(snapshot.paint_at)
        if snapshot.album_window is not None:
            assert all(
                isfinite(value)
                for value in (
                    snapshot.album_window.eligible_at,
                    snapshot.album_window.preferred_at,
                    snapshot.album_window.latest_at,
                )
            )


def test_standalone_album_preserves_not_joined_and_finishes_once(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshots: list[UserRunSnapshot] = []
    failures: list[str] = []
    user = SimpleNamespace(identifier="one")
    fixed = START + timedelta(days=1)

    @asynccontextmanager
    async def create(_user: Any) -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace()

    async def run_cycle(
        _context: SimpleNamespace,
        _config: AlbumConfig,
        *,
        combined: bool,
        initial: bool,
        once: bool,
        progress: ProgressTracker,
    ) -> None:
        assert combined is False
        assert once is True
        assert initial
        progress.begin_album()
        progress.not_joined()

    @asynccontextmanager
    async def playwright_context() -> AsyncGenerator[None]:
        yield None

    monkeypatch.setattr(album_runner, "datetime", SimpleNamespace(now=lambda _zone: fixed))
    monkeypatch.setattr(UsersConfig, "load", lambda: SimpleNamespace(users=[user]))
    monkeypatch.setattr(UserContext, "create", create)
    monkeypatch.setattr(album_runner, "run_cycle", run_cycle)
    monkeypatch.setattr(album_runner, "create_playwright_context", playwright_context)

    result = anyio.run(
        lambda: album_runner.run_album(
            AlbumConfig(), once=True, on_progress=snapshots.append, on_user_failed=failures.append
        )
    )

    assert result is True
    assert failures == []
    assert [snapshot.phase for snapshot in snapshots] == ["starting", "album", "album", "finished"]
    assert snapshots[-1].album_status == "not_joined"
    assert snapshots[-1].album is None
    assert snapshots[-1].paint_at is None


def test_combined_session_schedules_album_window_and_preserves_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots: list[UserRunSnapshot] = []
    clock = 100.0
    user = cast("Any", SimpleNamespace(identifier="one"))
    worker = session.UserSession(user, AlbumConfig(), on_progress=snapshots.append)
    window = AlbumWindow(eligible_at=110, preferred_at=120, latest_at=130)
    base = int((START + timedelta(days=1)).timestamp() * 1000)
    state = album_state(base, energy=5)

    @asynccontextmanager
    async def create(_user: Any) -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace()

    async def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay
        await anyio.lowlevel.checkpoint()

    paints: list[Wait | Literal["finished"]] = [Wait(wake_at=200), "finished"]
    albums = 0

    async def paint(_context: UserContext, *, first_cycle: bool) -> Wait | Literal["finished"]:
        assert first_cycle
        return paints.pop(0)

    async def album(
        _context: SimpleNamespace,
        _config: AlbumConfig,
        *,
        combined: bool,
        initial: bool,
        early: bool,
        progress: ProgressTracker,
    ) -> AlbumWindow | None:
        nonlocal albums
        assert initial is (albums == 0)
        assert combined is True
        assert early is False
        progress.begin_album()
        albums += 1
        if albums == 1:
            progress.observe_album(state, holds=1, taps=2, opened=1, pasted=1, trades=1, spent=20)
            return window
        return None

    monkeypatch.setattr(session.UserContext, "create", create)
    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(session.anyio, "sleep", sleep)
    monkeypatch.setattr(task, "active", lambda: True)
    monkeypatch.setattr(worker.painter, "run_cycle", paint)
    monkeypatch.setattr(task, "run_cycle", album)

    anyio.run(worker.run)

    assert albums == 2
    assert [snapshot.phase for snapshot in snapshots] == [
        "starting",
        "painting",
        "album",
        "album",
        "waiting",
        "album",
        "waiting",
        "painting",
        "finished",
    ]
    assert snapshots[0].album_status == "pending"
    assert snapshots[2].paint_at == 200
    assert snapshots[2].album_window is None
    observed = snapshots[3]
    assert observed.album is not None
    assert observed.album_status == "active"
    assert observed.album.holds == 1
    assert observed.album.taps == 2
    assert observed.album.spent == 20
    waiting = snapshots[4]
    assert waiting.paint_at == 200
    assert waiting.album_window == window
    assert waiting.album is not None
    assert waiting.album.energy == 5
    second_album = snapshots[5]
    assert second_album.paint_at == 200
    assert second_album.album_window is None
    ended_wait = snapshots[6]
    assert ended_wait.album_status == "finished"
    assert second_album.album is None
    assert ended_wait.album is None
    finished_paint = snapshots[7]
    assert finished_paint.phase == "painting"
    assert finished_paint.album_status == "finished"
    terminal = snapshots[-1]
    assert terminal.phase == "finished"
    assert terminal.album_status == "finished"
    assert terminal.paint_at is None
    assert terminal.album_window is None
    assert terminal.album is None


def test_combined_first_paint_continue_hides_initial_album_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots: list[UserRunSnapshot] = []
    clock = 100.0
    user = cast("Any", SimpleNamespace(identifier="one"))
    worker = session.UserSession(user, AlbumConfig(), on_progress=snapshots.append)
    paints: list[Literal["continue", "finished"]] = ["continue", "finished"]
    first_cycles: list[bool] = []

    @asynccontextmanager
    async def create(_user: Any) -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace()

    async def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay
        await anyio.lowlevel.checkpoint()

    async def paint(_context: UserContext, *, first_cycle: bool) -> Literal["continue", "finished"]:
        first_cycles.append(first_cycle)
        return paints.pop(0)

    async def album(
        _context: SimpleNamespace,
        _config: AlbumConfig,
        *,
        combined: bool,
        initial: bool,
        early: bool,
        progress: ProgressTracker,
    ) -> None:
        assert initial
        assert combined is True
        assert early is False
        progress.begin_album()

    monkeypatch.setattr(session.UserContext, "create", create)
    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(session.anyio, "sleep", sleep)
    monkeypatch.setattr(session.random, "uniform", lambda _low, _high: 1.0)
    monkeypatch.setattr(task, "active", lambda: True)
    monkeypatch.setattr(worker.painter, "run_cycle", paint)
    monkeypatch.setattr(task, "run_cycle", album)

    anyio.run(worker.run)

    assert [snapshot.phase for snapshot in snapshots] == [
        "starting",
        "painting",
        "waiting",
        "painting",
        "album",
        "finished",
    ]
    assert first_cycles == [True, False]
    assert snapshots[2].paint_at == 101
    assert snapshots[2].album_window is None
    assert snapshots[4].album_window is None
    assert snapshots[-1].phase == "finished"


def test_combined_album_failure_publishes_error_and_keeps_painting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots: list[UserRunSnapshot] = []
    clock = 100.0
    user = SimpleNamespace(identifier="one")
    worker = session.UserSession(cast("Any", user), AlbumConfig(), on_progress=snapshots.append)

    @asynccontextmanager
    async def create(_user: Any) -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace()

    async def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay
        await anyio.lowlevel.checkpoint()

    paints: list[Wait | Literal["finished"]] = [Wait(wake_at=200), "finished"]

    async def paint(_context: UserContext, *, first_cycle: bool) -> Wait | Literal["finished"]:
        assert first_cycle
        return paints.pop(0)

    async def album(
        _context: SimpleNamespace,
        _config: AlbumConfig,
        *,
        combined: bool,
        initial: bool,
        early: bool,
        progress: ProgressTracker,
    ) -> None:
        assert initial
        assert combined is True
        assert early is False
        progress.begin_album()
        raise TimeoutError("unconfirmed purchase")

    monkeypatch.setattr(session.UserContext, "create", create)
    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(session.anyio, "sleep", sleep)
    monkeypatch.setattr(task, "active", lambda: True)
    monkeypatch.setattr(worker.painter, "run_cycle", paint)
    monkeypatch.setattr(task, "run_cycle", album)

    anyio.run(worker.run)

    assert worker.album_failed is True
    assert [snapshot.phase for snapshot in snapshots] == [
        "starting",
        "painting",
        "album",
        "error",
        "waiting",
        "painting",
        "error",
    ]
    assert snapshots[3].album_status == "error"
    assert snapshots[4].phase == "waiting"
    assert snapshots[4].album_status == "error"
    assert snapshots[4].paint_at == 200
    assert snapshots[-1].phase == "error"
    assert snapshots[-1].album_status == "error"


def test_combined_non_member_keeps_painting(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshots: list[UserRunSnapshot] = []
    clock = 100.0
    user = cast("Any", SimpleNamespace(identifier="one"))
    worker = session.UserSession(user, AlbumConfig(), on_progress=snapshots.append)
    paints: list[Wait | Literal["finished"]] = [Wait(wake_at=200), "finished"]
    albums = 0

    @asynccontextmanager
    async def create(_user: Any) -> AsyncGenerator[SimpleNamespace]:
        yield SimpleNamespace()

    async def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay
        await anyio.lowlevel.checkpoint()

    async def paint(_context: UserContext, *, first_cycle: bool) -> Wait | Literal["finished"]:
        assert first_cycle
        return paints.pop(0)

    async def album(
        _context: SimpleNamespace,
        _config: AlbumConfig,
        *,
        combined: bool,
        initial: bool,
        early: bool,
        progress: ProgressTracker,
    ) -> None:
        nonlocal albums
        assert initial is (albums == 0)
        assert combined is True
        assert early is False
        progress.begin_album()
        albums += 1
        progress.not_joined()

    monkeypatch.setattr(session.UserContext, "create", create)
    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(session.anyio, "sleep", sleep)
    monkeypatch.setattr(task, "active", lambda: True)
    monkeypatch.setattr(worker.painter, "run_cycle", paint)
    monkeypatch.setattr(task, "run_cycle", album)

    anyio.run(worker.run)

    assert albums == 1
    assert [snapshot.phase for snapshot in snapshots] == [
        "starting",
        "painting",
        "album",
        "album",
        "waiting",
        "painting",
        "finished",
    ]
    assert snapshots[3].album_status == "not_joined"
    assert snapshots[4].album_status == "not_joined"
    assert snapshots[4].paint_at == 200
    assert snapshots[-1].phase == "finished"
    assert snapshots[-1].album_status == "not_joined"
    assert snapshots[-1].album is None
