from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest

from app.exception import TokenExpired
from app.wplace import runner, session
from app.wplace.album import AlbumConfig, task
from app.wplace.album.model import START, AlbumResponse
from app.wplace.album.page import AlbumPage
from app.wplace.album.purchase import FINAL_ROUND, energy_goal, threshold
from app.wplace.page import UserContext
from app.wplace.paint import CycleResult, Retry, Wait


def test_refill_window_uses_server_charge_phase_without_changing_purchase_goal() -> None:
    config = AlbumConfig.model_validate({"auto_purchase": {"type": "balanced"}})
    stamp = int(START.timestamp() * 1000)
    state = AlbumResponse.model_validate(
        {
            "now": stamp,
            "me": {
                "chargeAt": stamp - 20000,
                "energy": 10,
                "gold": 0,
                "bar": 0,
                "clicks": 0,
                "packs": 0,
                "copies": 0,
                "placed": [],
                "stock": {},
                "upgrades": ["cell"] * 9,
            },
        }
    )
    window = task.refill_window(config, state, 20)
    assert window == task.AlbumWindow(eligible_at=80 * 60, preferred_at=170 * 60, latest_at=220 * 60)
    assert window.wake_at(200 * 60) == 200 * 60
    assert window.wake_at(221 * 60) == 170 * 60
    assert state.me is not None
    state.me.upgrades.clear()
    assert threshold(config, state.me, early=True) == 48
    assert threshold(config, state.me, early=False) == 95
    assert energy_goal(config, state.me) == 180
    state.now = int((FINAL_ROUND - timedelta(seconds=30)).timestamp() * 1000)
    state.me.charge_at = None
    assert task.refill_window(config, state, 10) == task.AlbumWindow(eligible_at=40, preferred_at=40, latest_at=40)
    state.now += 30000
    assert task.refill_window(config, state, 40) is None


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    clock = SimpleNamespace(now=100.0)

    async def sleep(delay: float) -> None:
        clock.now += delay
        await anyio.lowlevel.checkpoint()

    monkeypatch.setattr(task, "active", lambda: True)
    monkeypatch.setattr(runner, "is_album_active", lambda: True)
    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(session.anyio, "sleep", sleep)
    return clock


@pytest.mark.parametrize(("paint_at", "album_at", "early"), [(140, 140, True), (170, 170, False), (190, 160, False)])
def test_joint_priority_and_reuse(
    monkeypatch: pytest.MonkeyPatch, clock: SimpleNamespace, paint_at: int, album_at: int, early: bool
) -> None:
    worker = session.UserSession(cast("Any", SimpleNamespace(identifier="one")), AlbumConfig())
    events: list[tuple[str, UserContext, bool]] = []
    paints: list[CycleResult] = ["continue", Wait(wake_at=paint_at), "finished"]

    async def paint(context: UserContext, *, first_cycle: bool) -> CycleResult:
        events.append(("paint", context, first_cycle))
        return paints.pop(0)

    async def album(
        context: UserContext,
        _config: AlbumConfig,
        *,
        combined: bool,
        early: bool,
        initial: bool,
        progress: Any = None,
    ) -> task.AlbumWindow | None:
        assert combined
        assert progress is not None
        assert initial is (len(events) == 2)
        events.append(("album", context, early))
        if len(events) == 3:
            return task.AlbumWindow(eligible_at=130, preferred_at=160, latest_at=180)
        assert clock.now == album_at
        clock.now += 40
        return None

    monkeypatch.setattr(worker.painter, "run_cycle", paint)
    monkeypatch.setattr(task, "run_cycle", album)
    anyio.run(worker.run)
    first, second = events[0][1], events[3][1]
    assert first is not second
    assert not worker.album_failed
    assert events[:3] == [("paint", first, True), ("paint", first, False), ("album", first, False)]
    last = [("paint", second, True), ("album", second, early)]
    assert events[3:] == (last if paint_at <= album_at else last[::-1])


@pytest.mark.parametrize("account_wide", [False, True])
def test_retry_discards_context_and_respects_scope(
    monkeypatch: pytest.MonkeyPatch, clock: SimpleNamespace, *, account_wide: bool
) -> None:
    worker = session.UserSession(cast("Any", SimpleNamespace(identifier="one")), AlbumConfig())
    contexts: list[UserContext] = []
    starts: list[float] = []

    async def paint(context: UserContext, *, first_cycle: bool) -> CycleResult:
        assert first_cycle
        contexts.append(context)
        if len(contexts) == 1:
            return Retry(retry_at=200, account_wide=account_wide)
        assert clock.now == 200
        return "finished"

    async def album(context: UserContext, *_args: object, **_kwargs: object) -> None:
        assert _kwargs["initial"] is True
        assert context is not contexts[0]
        starts.append(clock.now)

    monkeypatch.setattr(worker.painter, "run_cycle", paint)
    monkeypatch.setattr(task, "run_cycle", album)
    anyio.run(worker.run)
    assert starts == [200 if account_wide else 100]
    assert not worker.album_failed


def test_uncertain_album_write_is_not_replayed_and_paint_continues(
    monkeypatch: pytest.MonkeyPatch, clock: SimpleNamespace
) -> None:
    users = [SimpleNamespace(identifier=name) for name in ("one", "two")]
    painted: list[str] = []
    attempted: list[str] = []

    async def paint(_self: Any, context: UserContext, *, first_cycle: bool) -> CycleResult:
        assert first_cycle
        name = context.user.identifier
        painted.append(name)
        return Wait(wake_at=clock.now + 60) if painted.count(name) == 1 else "finished"

    async def album(context: UserContext, *_args: object, **_kwargs: object) -> None:
        attempted.append(context.user.identifier)
        raise TimeoutError("unconfirmed purchase")

    monkeypatch.setattr(runner.UsersConfig, "load", lambda: SimpleNamespace(users=users))
    monkeypatch.setattr(session.Painter, "run_cycle", paint)
    monkeypatch.setattr(task, "run_cycle", album)
    assert not anyio.run(lambda: runner.setup_paint(album=AlbumConfig(users=["one"])))
    assert attempted == ["one"]
    assert sorted(painted) == ["one", "one", "two", "two"]


def test_album_authentication_failure_stops_account(monkeypatch: pytest.MonkeyPatch, clock: SimpleNamespace) -> None:
    worker = session.UserSession(cast("Any", SimpleNamespace(identifier="one")), AlbumConfig())

    async def paint(*_args: object, **_kwargs: object) -> Wait:
        return Wait(wake_at=clock.now + 60)

    async def album(*_args: object, **_kwargs: object) -> None:
        raise TokenExpired("expired")

    monkeypatch.setattr(worker.painter, "run_cycle", paint)
    monkeypatch.setattr(task, "run_cycle", album)
    with pytest.raises(TokenExpired):
        anyio.run(worker.run)


@pytest.mark.parametrize(
    ("combined", "early", "initial", "holds"),
    [
        (False, False, False, 0),
        (True, False, False, 0),
        (True, True, False, 1),
        (False, False, True, 1),
        (True, False, True, 1),
    ],
)
def test_initial_and_opportunistic_production_thresholds(
    monkeypatch: pytest.MonkeyPatch, *, combined: bool, early: bool, initial: bool, holds: int
) -> None:
    state = AlbumResponse.model_validate(
        {
            "now": int(START.timestamp() * 1000),
            "me": {
                "energy": 25,
                "gold": 0,
                "bar": 0,
                "clicks": 0,
                "packs": 0,
                "copies": 0,
                "placed": [],
                "stock": {},
                "upgrades": [],
            },
        }
    )
    page = AlbumPage(cast("Any", SimpleNamespace(locator=lambda _selector: None)))
    config = AlbumConfig(min_energy=50)

    async def open_album() -> AlbumResponse:
        return state

    async def hold(_player: Any) -> AlbumResponse:
        assert state.me is not None
        state.me.energy = 0
        return state

    monkeypatch.setattr(page, "open", open_album)
    monkeypatch.setattr(page, "_hold", hold)
    result = anyio.run(lambda: page.cycle(config, combined=combined, early=early, initial=initial))
    assert result.me is not None
    assert result.me.energy == 25 * (1 - holds)
    assert config.min_energy == 50


def test_expired_album_does_not_open_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task, "datetime", SimpleNamespace(now=lambda _zone: task.END))
    assert anyio.run(lambda: task.run_cycle(cast("Any", None), AlbumConfig(), combined=True, initial=True)) is None
