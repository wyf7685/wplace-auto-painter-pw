from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Literal, cast

import anyio
import pytest

from app.exception import PaintFinished
from app.wplace import session
from app.wplace.album.progress import AlbumStatus, RunPhase, UserRunSnapshot
from app.wplace.page import UserContext
from app.wplace.paint import Retry, Wait


@pytest.mark.parametrize(("cleanup", "remaining"), [(8, 52), (75, 0)])
def test_session_reuses_context_and_counts_cleanup_towards_wait(
    monkeypatch: pytest.MonkeyPatch, cleanup: int, remaining: int
) -> None:
    user = cast("Any", SimpleNamespace(identifier="one"))
    worker = session.UserSession(user)
    clock = 100.0
    contexts: list[UserContext] = []
    actions: list[tuple[str, float]] = []

    @asynccontextmanager
    async def create(_user: Any) -> AsyncGenerator[UserContext]:
        nonlocal clock
        ctx = UserContext(user)
        contexts.append(ctx)
        try:
            yield ctx
        finally:
            actions.append(("close", len(contexts)))
            clock += cleanup

    async def cycle(ctx: UserContext, limit: float) -> Literal["continue"] | Wait:
        assert ctx is contexts[-1]
        actions.append(("cycle", limit))
        if len(contexts) == 2:
            raise PaintFinished("done")
        if len(actions) < 4:
            return "continue"
        return Wait(wake_at=clock + 60)

    async def sleep(delay: float) -> None:
        nonlocal clock
        actions.append(("sleep", delay))
        clock += delay

    monkeypatch.setattr(session.UserContext, "create", create)
    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(session.random, "uniform", lambda low, high: (low + high) / 2)
    monkeypatch.setattr(session.anyio, "sleep", sleep)
    monkeypatch.setattr(worker.painter, "_run_once", cycle)
    anyio.run(worker.run)
    assert actions == [
        ("cycle", 10),
        ("sleep", 1.5),
        ("cycle", float("inf")),
        ("cycle", float("inf")),
        ("close", 1),
        ("sleep", remaining),
        ("cycle", 10),
        ("close", 2),
    ]


def test_first_cycle_wait_does_not_start_another_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    user = cast("Any", SimpleNamespace(identifier="one"))
    worker = session.UserSession(user)
    seen: list[UserContext] = []
    waits: list[float] = []

    async def cycle(ctx: UserContext, _limit: float) -> Wait:
        seen.append(ctx)
        if len(seen) == 1:
            return Wait(wake_at=145)
        raise PaintFinished("done")

    async def sleep(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=lambda: 100.0 + sum(waits)))
    monkeypatch.setattr(session.anyio, "sleep", sleep)
    monkeypatch.setattr(worker.painter, "_run_once", cycle)
    anyio.run(worker.run)
    assert waits == [45]
    assert seen[0] is not seen[1]


def test_user_session_paint_only_emits_phases_and_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshots: list[UserRunSnapshot] = []
    clock = 100.0
    user = cast("Any", SimpleNamespace(identifier="one"))
    worker = session.UserSession(user, on_progress=snapshots.append)
    results: list[Wait | Retry | Literal["finished"]] = [
        Retry(retry_at=200, account_wide=False),
        Wait(wake_at=260),
        "finished",
    ]

    async def cycle(_context: UserContext, *, first_cycle: bool) -> Wait | Retry | Literal["finished"]:
        assert first_cycle
        return results.pop(0)

    async def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay
        await anyio.lowlevel.checkpoint()

    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(session.anyio, "sleep", sleep)
    monkeypatch.setattr(worker.painter, "run_cycle", cycle)

    anyio.run(worker.run)

    assert [snapshot.phase for snapshot in snapshots] == [
        RunPhase.STARTING,
        RunPhase.PAINTING,
        RunPhase.WAITING,
        RunPhase.PAINTING,
        RunPhase.WAITING,
        RunPhase.PAINTING,
        RunPhase.FINISHED,
    ]
    assert all(snapshot.album_status is AlbumStatus.INACTIVE for snapshot in snapshots)
    assert all(snapshot.album is None and snapshot.album_window is None for snapshot in snapshots)
    retry_wait = snapshots[2]
    assert retry_wait.paint_at == 200
    assert retry_wait.paint_retry is True
    normal_wait = snapshots[4]
    assert normal_wait.paint_at == 260
    assert normal_wait.paint_retry is False
    assert snapshots[-1].paint_at is None
    assert snapshots[-1].paint_retry is False


def test_session_cancellation_closes_live_context(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshots: list[UserRunSnapshot] = []
    user = cast("Any", SimpleNamespace(identifier="one"))
    worker = session.UserSession(user, on_progress=snapshots.append)
    closed = False

    @asynccontextmanager
    async def create(_user: Any) -> AsyncGenerator[UserContext]:
        nonlocal closed
        try:
            yield UserContext(user)
        finally:
            closed = True

    async def exercise() -> None:
        started = anyio.Event()

        async def cycle(_ctx: UserContext, _limit: float) -> None:
            started.set()
            await anyio.sleep_forever()

        monkeypatch.setattr(worker.painter, "_run_once", cycle)
        async with anyio.create_task_group() as group:
            group.start_soon(worker.run)
            await started.wait()
            group.cancel_scope.cancel()

    monkeypatch.setattr(session.UserContext, "create", create)
    anyio.run(exercise)
    assert closed
    assert snapshots[-1].phase is RunPhase.STOPPED
    assert snapshots[-1].album_status is AlbumStatus.INACTIVE
    assert snapshots[-1].paint_at is None
