import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from threading import Event as Gate
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import anyio
import pytest

from app.wplace.album import AlbumConfig
from app.wplace.album.feedback import Feedback, recording
from app.wplace.album.feedback import trace as trace_module
from app.wplace.album.feedback.model import Event, Resources
from app.wplace.album.feedback.storage import FeedbackStore
from app.wplace.album.feedback.trace import Run, current, start_run, trace_cycle
from app.wplace.album.model import START, AlbumResponse, Player
from app.wplace.album.page import AlbumPage
from app.wplace.album.progress import STICKER_RARITY, ProgressTracker
from app.wplace.album.purchase import Purchase, plan_purchase
from tests.wplace.album.test_album_progress import _FakeHoldPage, album_state


@pytest.fixture
def sink(tmp_path: Path) -> Iterator[Feedback]:
    recorder = Feedback(tmp_path / "feedback", lambda _: None)
    try:
        yield recorder
    finally:
        recorder.close()


def read_events(sink: Feedback, path: Path) -> list[Event]:
    sink.export(path)
    with ZipFile(path) as package:
        return [Event.model_validate_json(line) for line in package.read("events.jsonl").splitlines()]


def test_default_no_history_and_revoke_during_cycle(sink: Feedback, tmp_path: Path) -> None:
    config = AlbumConfig()
    with recording(sink, "album"):
        start_run(1)
        with trace_cycle(config, initial=True, early=False) as cycle:
            assert cycle is None
        assert not (tmp_path / "feedback").exists()
        sink.set_enabled(True)
        with trace_cycle(config, initial=False, early=False) as cycle:
            assert cycle is not None
            cycle.bind(124)
            cycle.begin(album_state(1), 50)
            sink.set_enabled(False)
            assert current() is None
            sink.set_enabled(True)
            cycle.emit("hold_started")
        events = read_events(sink, tmp_path / "before.zip")
        assert [e.event for e in events] == ["run_started", "cycle_started"]
        sink.clear()
        with trace_cycle(config, initial=False, early=True) as cycle:
            assert cycle is not None
            cycle.bind(124)
            cycle.begin(album_state(2), 25)
        fresh = read_events(sink, tmp_path / "after.zip")
        assert fresh[-1].account_id != events[-1].account_id
        assert fresh[-1].run_id != events[-1].run_id
    with trace_cycle(config, initial=False, early=False) as cli:
        assert cli is None


def test_revoke_at_first_recorded_cycle(sink: Feedback, monkeypatch: pytest.MonkeyPatch) -> None:
    start = Run.start

    def revoke(run: Run, accounts: int) -> bool:
        sink.set_enabled(False)
        return start(run, accounts)

    with recording(sink, "album"):
        start_run(1)
        sink.set_enabled(True)
        with monkeypatch.context() as patch:
            patch.setattr(Run, "start", revoke)
            with trace_cycle(AlbumConfig(), initial=False, early=False) as cycle:
                assert cycle is None
        assert sink.stats().events == 0
        sink.set_enabled(True)
        with trace_cycle(AlbumConfig(), initial=False, early=False) as cycle:
            assert cycle is not None
            cycle.begin(album_state(1), 50)
        assert sink.stats().cycles == 1


def test_concurrent_cycles_are_isolated_and_do_not_export_inputs(sink: Feedback, tmp_path: Path) -> None:
    sink.set_enabled(True)
    private = "private-sentinel"
    config = AlbumConfig(users=[private])
    initial = album_state(1, energy=1, gold=53, stock={private: 1}, upgrades=[private, "luck"])
    final = album_state(2, gold=0, copies=1, placed=(private, "elf"), stock={private: 1, "gift": 1})
    final.result = {
        "gold": 3,
        "cookie": private,
        "opens": [
            {
                "albums": 1,
                "stickers": [
                    {"sticker": "elf", "new": True, "token": private},
                    {"sticker": private},
                    {"sticker": {"name": private}},
                ],
            }
        ],
    }

    async def account(user: int) -> None:
        with trace_cycle(config, initial=True, early=False) as trace:
            assert trace is not None
            trace.bind(user)
            trace.begin(initial, 50)
            await anyio.lowlevel.checkpoint()
            assert current() is trace
            trace.action = "hold"
            trace.transition("click_batch", final, clicks=1)

    async def run() -> None:
        with recording(sink, "combined"):
            start_run(2)
            async with anyio.create_task_group() as group:
                for user in (81003456, 89006789):
                    group.start_soon(account, user)

    anyio.run(run)
    path = tmp_path / "results.zip"
    events = read_events(sink, path)
    assert sink.stats().accounts == 2
    assert sink.stats().cycles == 2
    assert events[0].accounts == 2
    assert events[-1].event == "run_finished"
    assert (events[-1].accounts, events[-1].cycles) == (2, 2)
    times = [e.run_elapsed_ms for e in events if e.run_elapsed_ms is not None]
    assert len(times) == len(events)
    assert times == sorted(times)
    assert len({e.run_id for e in events}) == 1
    for account_id in (sink.anonymize(81003456), sink.anonymize(89006789)):
        assert account_id
        rows = [e for e in events if e.account_id == account_id]
        assert len({e.cycle_id for e in rows}) == 1
        assert [e.seq for e in rows] == [1, 2, 3, 4]
        assert rows[1].opens is not None
        assert [s.sticker for s in rows[1].opens[0].stickers] == ["elf"]
        assert rows[2].event == "album_completed"
        assert rows[2].gold_cleared is None
        assert rows[2].before is not None
        assert rows[2].before.gold == 53
    with ZipFile(path) as package:
        contents = b"".join(package.read(name) for name in package.namelist())
        for value in (private, "81003456", "89006789", "cookie", "token"):
            assert value.encode() not in contents
    assert sink.stats().dropped == 0


@pytest.mark.parametrize("reported", [None, 0, 2])
def test_unconfirmed_purchase_retains_only_safe_failure_facts(
    sink: Feedback, tmp_path: Path, reported: int | None
) -> None:
    sink.set_enabled(True)
    initial = album_state(1, gold=200)

    async def run() -> None:
        with recording(sink, "album_once"), trace_cycle(AlbumConfig(), initial=True, early=False) as trace:
            assert trace is not None
            trace.bind(456)
            trace.begin(initial, 50)
            trace.decision(
                initial,
                "surplus",
                Purchase(item="packs", price=100),
                hold=False,
                unpack=False,
                ready=False,
                trade=False,
            )
            trace.received = True
            trace.pending_snapshot = album_state(2, gold=75)
            if reported is not None:
                pack = {"albums": 1, "fever": True, "stickers": [{"sticker": "elf", "new": True}, "private-sentinel"]}
                trace.pending_snapshot.result = {"opens": [pack, "private-sentinel"] if reported else []}
            raise RuntimeError("sensitive exception")

    with pytest.raises(RuntimeError, match="sensitive exception"):
        anyio.run(run)
    events = read_events(sink, tmp_path / "fail.zip")
    purchase, cycle, outcome = events[-3:]
    assert purchase.event == "purchase_failed"
    assert purchase.received
    assert purchase.state is not None
    assert purchase.state.gold == 75
    assert purchase.opened == reported
    if reported:
        assert purchase.opens is not None
        (pack,) = purchase.opens
        assert pack.albums == 1
        assert pack.fever is True
        (drop,) = pack.stickers
        assert drop.sticker == "elf"
        assert drop.new is True
    else:
        assert purchase.opens == (() if reported == 0 else None)
    with ZipFile(tmp_path / "fail.zip") as package:
        assert b"private-sentinel" not in package.read("events.jsonl")
    assert cycle.reason == "purchase_unconfirmed"
    assert cycle.event == "cycle_failed"
    assert outcome.event == "run_failed"


@pytest.mark.parametrize("tail", ["reset", "fever", "purchase", "failed"])
def test_liquidation_drains_tail_before_buying(
    sink: Feedback, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail: str
) -> None:
    sink.set_enabled(True)
    config = AlbumConfig.model_validate({"auto_purchase": {"type": "balanced", "retain_gold": 50}})
    stamp = int(START.timestamp() * 1000) + 71 * 3_600_000
    placed = tuple(STICKER_RARITY)[:47]

    def snapshot(clicks: int, gold: int, copies: int = 4) -> AlbumResponse:
        state = album_state(
            stamp + clicks,
            energy=4 - clicks,
            clicks=clicks,
            copies=copies,
            gold=gold,
            mice=2,
            placed=placed if copies == 4 else (),
            upgrades=["tools", "luck", "coins", "recharge", *(["cell"] * 40)],
        )
        state.day = 3
        return state

    initial = snapshot(0, 1046)
    trigger = snapshot(1, 1050)
    late = snapshot(2, 0, 5) if tail == "reset" else snapshot(2, 1054)
    if tail == "fever":
        assert late.me is not None
        late.me.fever_energy = 2
    final = snapshot(4, 8, 5)
    browser = _FakeHoldPage([trigger, late, final])
    page = AlbumPage(cast("Any", browser), context=Mock())
    monkeypatch.setattr(page, "open", AsyncMock(return_value=initial))
    monkeypatch.setattr(page, "_close", AsyncMock())

    async def flush(seconds: float) -> None:
        assert seconds >= 2
        assert browser.mouse.up_count == 1
        if tail == "failed":
            request = browser.responses.pop(0).request
            browser.handlers["request"](request)
            browser.handlers["requestfailed"](request)
        else:
            browser.emit_response()

    async def buy(player: Player, order: Purchase) -> AlbumResponse:
        assert tail == "purchase"
        assert player.clicks == 2
        assert order == Purchase(item="packs", price=1000, count=10)
        result = snapshot(2, 0, 5)
        result.result = {"opens": [{"albums": 1}]}
        order.verify(player, result)
        return result

    monkeypatch.setattr(anyio, "sleep", flush)
    monkeypatch.setattr(page, "_buy", buy)
    with recording(sink, "album_once"), trace_cycle(config, initial=True, early=False):
        if tail == "failed":
            with pytest.raises(RuntimeError, match="Unconfirmed house clicks"):
                anyio.run(lambda: page.cycle(config, combined=False, early=False, initial=True))
            return
        result = anyio.run(lambda: page.cycle(config, combined=False, early=False, initial=True))
    assert result == final
    events = read_events(sink, tmp_path / "liquidation.zip")
    assert [e.reason for e in events if e.event == "hold_finished"] == ["liquidation", "exhausted"]
    assert not any(e.event == "hold_interrupted" for e in events)
    orders = [e for e in events if e.event == "decision" and e.action == "purchase"]
    assert [e.phase for e in orders] == (["liquidation"] if tail == "purchase" else [])
    if tail == "fever":
        assert any(e.reason == "fever_priority" for e in events)
    assert sink.stats().dropped == 0


def test_liquidation_carries_premium_energy_into_next_album(
    sink: Feedback, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink.set_enabled(True)
    config = AlbumConfig.model_validate({"auto_purchase": {"type": "balanced", "target_hours": 8, "retain_gold": 50}})
    stamp = int((START + timedelta(days=4)).timestamp() * 1000)
    skills = ["tools", "luck", "recharge", "coins", "bonus", "festive"]

    def snapshot(cells: int, gold: int, energy: int, copies: int = 10, clicks: int = 0) -> AlbumResponse:
        state = album_state(
            stamp + clicks,
            energy=energy,
            clicks=clicks,
            copies=copies,
            gold=gold,
            mice=2,
            placed=tuple(STICKER_RARITY)[:49] if copies == 10 else (),
            upgrades=[*skills, *(["cell"] * cells)],
        )
        state.day = 5
        return state

    reset = snapshot(61, 0, 30, 11)
    reset.result = {"opens": [{"albums": 1}]}
    final = snapshot(61, 0, 0, 11, 30)
    page = AlbumPage(cast("Any", _FakeHoldPage([final])), context=Mock())
    monkeypatch.setattr(page, "open", AsyncMock(return_value=snapshot(59, 1685, 0)))
    monkeypatch.setattr(page, "_close", AsyncMock())
    responses = iter([snapshot(60, 1370, 15), snapshot(61, 1050, 30), reset])

    async def buy(player: Player, order: Purchase) -> AlbumResponse:
        result = next(responses)
        order.verify(player, result)
        return result

    monkeypatch.setattr(page, "_buy", buy)
    with recording(sink, "album_once"), trace_cycle(config, initial=True, early=False):
        result = anyio.run(lambda: page.cycle(config, combined=False, early=False, initial=True))
    assert result == final
    events = read_events(sink, tmp_path / "premium.zip")
    orders = [e for e in events if e.event == "decision" and e.action == "purchase"]
    assert [(e.reason, e.price) for e in orders] == [
        ("capacity_liquidation_premium", 315),
        ("capacity_liquidation_premium", 320),
        ("buy_bulk_packs", 1000),
    ]
    hold = next(e for e in events if e.event == "hold_started")
    assert hold.state is not None
    assert (hold.state.copies, hold.state.energy) == (11, 30)


def test_recovered_hold_replays_fever_and_automatic_packs(
    sink: Feedback, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink.set_enabled(True)
    start = album_state(1, energy=2, copies=1)
    active = album_state(2, energy=1, clicks=1, gold=3, copies=1, placed=("gift",))
    assert active.me is not None
    active.me.fever_energy = 1
    active.me.fever_until = 12002
    active.result = {"gold": 3, "opens": [{"stickers": [{"sticker": "gift", "new": True}], "fever": True}]}
    browser = _FakeHoldPage([active, album_state(3, clicks=3, gold=9, copies=1, placed=("gift",))])
    browser.responses[0].request.post_data_buffer = b'{"clicks":1,"fever":0,"id":"private-sentinel"}'
    browser.responses[1].request.post_data_buffer = b'{"clicks":1,"fever":1}'
    browser.monitor.evaluate.side_effect = ["blur", None]
    page = AlbumPage(cast("Any", browser), context=Mock())
    monkeypatch.setattr(page, "open", AsyncMock(return_value=start))
    config = AlbumConfig()
    with recording(sink, "album_once"), trace_cycle(config, initial=True, early=False):
        anyio.run(lambda: page.cycle(config, combined=False, early=False, initial=True))
    events = read_events(sink, tmp_path / "hold.zip")
    batches = [event for event in events if event.event == "click_batch"]
    assert [e.gold_earned for e in batches] == [3, 6]
    assert [(e.request_clicks, e.request_fever, e.clicks) for e in batches] == [(1, 0, 1), (1, 1, 2)]
    assert [(e.fever_state_before, e.state.fever_state) for e in batches if e.state] == [
        ("inactive", "active"),
        ("active", "inactive"),
    ]
    assert (batches[1].fever_energy_before, batches[1].fever_remaining_ms_before) == (1, 12000)
    assert all(e.pending == 0 and e.duration_ms is not None for e in batches)
    with ZipFile(tmp_path / "hold.zip") as archive:
        assert b"private-sentinel" not in archive.read("events.jsonl")
    assert [e.event for e in events if e.event.startswith("fever_")] == ["fever_started", "fever_finished"]
    assert [e.event for e in events if e.event.startswith("hold_")] == [
        "hold_started",
        "hold_interrupted",
        "hold_recovered",
        "hold_finished",
    ]
    final = next(e for e in events if e.event == "cycle_finished")
    assert (final.clicks, final.opened, final.placed) == (3, 1, 1)
    assert sink.stats().dropped == 0


@pytest.mark.parametrize("body", [b"{", b"[]", b'{"clicks":true,"fever":"private-sentinel"}'])
def test_queued_clicks_keep_request_and_fever_state_per_response(
    sink: Feedback, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    sink.set_enabled(True)
    start = album_state(1, energy=1)
    pending = album_state(2, clicks=1)
    active = album_state(3, clicks=4)
    assert pending.me is not None
    assert active.me is not None
    pending.me.fever_energy = 150
    active.me.fever_energy = 147
    active.me.fever_until = 10003
    browser = _FakeHoldPage([pending, active, active])
    browser.responses[0].request.post_data_buffer = body
    browser.responses[1].request.post_data_buffer = b'{"clicks":1,"fever":3}'
    browser.responses[2].request.post_data_buffer = b'{"clicks":4,"fever":0,"id":"private-sentinel"}'

    async def send_all() -> None:
        while browser.responses:
            browser.emit_response()

    monkeypatch.setattr(browser.mouse, "down", send_all)
    page = AlbumPage(cast("Any", browser), context=Mock())
    monkeypatch.setattr(page, "open", AsyncMock(return_value=start))
    config = AlbumConfig()

    async def run() -> None:
        with recording(sink, "album_once"), trace_cycle(config, initial=True, early=False):
            await page.cycle(config, combined=False, early=False, initial=True)

    with pytest.raises(RuntimeError, match="House hold made no progress"):
        anyio.run(run)
    events = read_events(sink, tmp_path / "queued.zip")
    first, second, failed = [e for e in events if e.event in ("click_batch", "click_failed")]
    assert (first.request_clicks, first.request_fever, first.pending) == (None, None, 2)
    assert (second.request_clicks, second.request_fever, second.pending) == (1, 3, 1)
    assert second.state is not None
    assert (second.fever_state_before, second.state.fever_state) == ("pending", "active")
    assert (failed.event, failed.request_clicks, failed.request_fever, failed.clicks) == ("click_failed", 4, 0, 0)
    assert failed.before == second.state == failed.state
    assert sink.stats().dropped == 0
    with ZipFile(tmp_path / "queued.zip") as archive:
        assert b"private-sentinel" not in archive.read("events.jsonl")


@pytest.mark.parametrize("fault", ["http", "timeout", "malformed", "no_progress", "membership_lost"])
def test_failed_resume_never_reports_recovery(
    sink: Feedback, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    sink.set_enabled(True)
    start = album_state(1, energy=2)
    final = AlbumResponse(now=3, me=None) if fault == "membership_lost" else album_state(3, energy=0, clicks=1)
    browser = _FakeHoldPage([album_state(2, energy=1, clicks=1), final])
    browser.monitor.evaluate.side_effect = ["blur", None]
    response = browser.responses[-1]
    if fault == "http":
        response.status = 429
    elif fault == "timeout":
        monkeypatch.setattr(response, "body", AsyncMock(side_effect=TimeoutError))
    elif fault == "malformed":
        monkeypatch.setattr(response, "body", AsyncMock(return_value=b"{"))
    progress = ProgressTracker("one", album=True)
    page = AlbumPage(cast("Any", browser), progress, context=Mock())
    monkeypatch.setattr(page, "open", AsyncMock(return_value=start))
    config = AlbumConfig()

    async def run() -> None:
        with recording(sink, "album_once"), trace_cycle(config, initial=True, early=False):
            await page.cycle(config, combined=False, early=False, initial=True)

    with pytest.raises((RuntimeError, TimeoutError, ValueError)):
        anyio.run(run)
    events = read_events(sink, tmp_path / "failed.zip")
    kinds = [event.event for event in events]
    if fault == "membership_lost":
        failed = next(e for e in events if e.event == "click_failed")
        assert (failed.reason, failed.clicks, failed.state) == ("unexpected_response", None, None)
        assert progress.snapshot().album_status == "not_joined"
    elif fault == "no_progress":
        failed = next(e for e in events if e.event == "click_failed")
        assert failed.before is not None
        assert failed.state is not None
        assert (failed.before.energy, failed.state.energy, failed.clicks) == (1, 0, 0)
        assert (failed.reason, failed.status, failed.pending) == ("click_no_progress", 200, 0)
        assert failed.duration_ms is not None
        assert events[-2].state == failed.before
        assert kinds.count("click_batch") == 1
    assert "hold_interrupted" in kinds
    assert "hold_recovered" not in kinds
    assert kinds[-2:] == ["cycle_failed", "run_failed"]


def test_shared_timeline_and_identity_restart(sink: Feedback, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = 100.0
    monkeypatch.setattr(trace_module, "monotonic", lambda: clock)
    monkeypatch.setattr(trace_module, "get_commit_hash", lambda: "a" * 40)
    sink.set_enabled(True)
    with recording(sink, "combined"):
        start_run(3)
        for _ in range(2):
            clock += 1
            with trace_cycle(AlbumConfig(), initial=False, early=False) as cycle:
                assert cycle is not None
                clock += 0.5
                cycle.bind(7)
                cycle.begin(album_state(1), 50)
        clock += 1
    events = read_events(sink, tmp_path / "timeline.zip")
    assert events[0].app_commit == "a" * 40
    assert events[0].strategy_version is not None
    assert [(e.elapsed_ms, e.run_elapsed_ms) for e in events if e.event == "cycle_started"] == [
        (500, 1500),
        (500, 3000),
    ]
    assert (events[-1].duration_ms, events[-1].accounts, events[-1].cycles) == (4000, 1, 2)
    monkeypatch.setattr(trace_module, "get_commit_hash", lambda: "private-sentinel")
    with recording(sink, "album"):
        start_run(1)
        sink.set_enabled(False)
    records = read_events(sink, tmp_path / "revoked.zip")
    assert records[-1].event == "run_started"
    assert records[-1].app_commit is None


@pytest.mark.parametrize(
    ("energy", "until", "expected"),
    [(0, None, "inactive"), (150, None, "pending"), (132, 11000, "active"), (1, 1000, "inactive")],
)
def test_fever_state_from_server_deadline(energy: int, until: int | None, expected: str) -> None:
    state = album_state(1000)
    assert state.me is not None
    state.me.fever_energy = energy
    state.me.fever_until = until
    resources = Resources.capture(state)
    assert resources is not None
    assert resources.fever_state == expected


def test_decision_keeps_production_and_skipped_purchase_separate(sink: Feedback, tmp_path: Path) -> None:
    sink.set_enabled(True)
    config = AlbumConfig.model_validate({"auto_purchase": {"type": "balanced"}})
    state = album_state(
        int((START + timedelta(days=2)).timestamp() * 1000),
        energy=10,
        gold=25,
        copies=1,
        mice=2,
        upgrades=["tools", "luck", "coins", "recharge", *(["cell"] * 12)],
    )
    state.day = 3
    with recording(sink, "album"), trace_cycle(config, initial=True, early=False) as cycle:
        assert cycle is not None
        cycle.begin(state, 240)
        order = plan_purchase(config, state, "production")
        cycle.decision(state, "production", order, hold=True, unpack=False, ready=False, trade=False)
    decision = next(e for e in read_events(sink, tmp_path / "decision.zip") if e.event == "decision")
    assert (decision.action, decision.reason, decision.purchase_skipped) == (
        "hold",
        "energy_available",
        "insufficient_gold",
    )


def test_write_failure_does_not_interrupt_hold(sink: Feedback, monkeypatch: pytest.MonkeyPatch) -> None:
    sink.set_enabled(True)
    monkeypatch.setattr(FeedbackStore, "append", Mock(side_effect=OSError("disk full")))
    start = album_state(1, energy=1)
    browser = _FakeHoldPage([album_state(2, energy=0, clicks=1, gold=3)])
    page = AlbumPage(cast("Any", browser), context=Mock())
    monkeypatch.setattr(page, "open", AsyncMock(return_value=start))
    with recording(sink, "album_once"), trace_cycle(AlbumConfig(), initial=True, early=False):
        result = anyio.run(lambda: page.cycle(AlbumConfig(), combined=False, early=False, initial=True))
    assert result.me is not None
    assert result.me.gold == 3
    assert sink.stats().failed
    assert sink.stats().dropped > 0


def test_export_is_an_ordered_snapshot_during_writes(
    sink: Feedback, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    sink.set_enabled(True)
    started, resume = Gate(), Gate()
    export = FeedbackStore.export

    def block(store: FeedbackStore, path: Path) -> None:
        started.set()
        assert resume.wait(5)
        export(store, path)

    monkeypatch.setattr(FeedbackStore, "export", block)
    path = tmp_path / "snapshot.zip"
    with recording(sink, "album"), trace_cycle(AlbumConfig(), initial=False, early=False) as trace:
        assert trace is not None
        trace.bind(99)
        trace.begin(album_state(1), 50)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(sink.export, path)
            assert started.wait(5)
            try:
                for _ in range(520):
                    trace.emit("hold_started")
            finally:
                resume.set()
            assert future.result().events == 2
    assert sink.stats().dropped >= 8
    with ZipFile(path) as package:
        assert json.loads(package.read("manifest.json"))["events"] == 2
        assert [json.loads(line)["event"] for line in package.read("events.jsonl").splitlines()] == [
            "run_started",
            "cycle_started",
        ]
