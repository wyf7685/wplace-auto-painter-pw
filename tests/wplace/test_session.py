from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Literal, cast

import anyio
import pytest

from app.exception import PaintFinished
from app.wplace import session
from app.wplace.page import UserContext
from app.wplace.paint import Retry, Wait
from app.wplace.progress import PaintPhase, PaintSnapshot, WaitReason


def test_progress_does_not_leak_between_runs_of_the_same_account() -> None:
    user = cast("Any", SimpleNamespace(identifier="one", min_paint_charges=10))
    events: list[PaintSnapshot] = []
    first = session.UserSession(user, on_progress=events.append)
    first.progress.submitted(3)
    session.UserSession(user).progress.submitted(7)
    second = session.UserSession(user, on_progress=events.append)
    second.progress.waiting(WaitReason.RETRY, 145)

    assert [(s.stats.pixels, s.stats.retries) for s in events] == [(3, 0), (0, 1)]


@pytest.mark.parametrize(("cleanup", "remaining"), [(8, 52), (75, 0)])
def test_session_reuses_context_and_counts_cleanup_towards_wait(
    monkeypatch: pytest.MonkeyPatch, cleanup: int, remaining: int
) -> None:
    user = cast("Any", SimpleNamespace(identifier="one", min_paint_charges=10))
    events: list[PaintSnapshot] = []
    worker = session.UserSession(user, on_progress=events.append)
    clock = 100.0
    contexts: list[UserContext] = []
    actions: list[tuple[str, float]] = []

    @asynccontextmanager
    async def create(_user: Any, **_kwargs: object) -> AsyncGenerator[UserContext]:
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
        return Wait(wake_at=clock + 60, reason=WaitReason.INTERVAL)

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
    assert [(s.reason, s.deadline) for s in events if s.phase is PaintPhase.WAITING] == [
        (WaitReason.INTERVAL, 101.5),
        (WaitReason.INTERVAL, 161.5),
    ]
    assert events[-1].phase is PaintPhase.FINISHED
    assert events[-1].deadline is None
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


@pytest.mark.parametrize("result", [Wait(wake_at=145, reason=WaitReason.LOW_BALANCE), Retry(retry_at=145)])
def test_first_cycle_wait_does_not_start_another_batch(monkeypatch: pytest.MonkeyPatch, result: Wait | Retry) -> None:
    user = cast("Any", SimpleNamespace(identifier="one", min_paint_charges=10))
    events: list[PaintSnapshot] = []
    worker = session.UserSession(user, on_progress=events.append)
    seen: list[UserContext] = []
    waits: list[float] = []

    async def cycle(ctx: UserContext, _limit: float) -> Wait | Retry:
        seen.append(ctx)
        if len(seen) == 1:
            return result
        raise PaintFinished("done")

    async def sleep(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=lambda: 100.0 + sum(waits)))
    monkeypatch.setattr(session.anyio, "sleep", sleep)
    monkeypatch.setattr(worker.painter, "_run_once", cycle)
    anyio.run(worker.run)
    assert waits == [45]
    (waiting,) = [s for s in events if s.phase is PaintPhase.WAITING]
    assert waiting.deadline == 145
    assert waiting.reason is (WaitReason.RETRY if isinstance(result, Retry) else WaitReason.LOW_BALANCE)
    assert events[-1].stats.retries == int(isinstance(result, Retry))
    assert seen[0] is not seen[1]


def test_session_cancellation_closes_live_context(monkeypatch: pytest.MonkeyPatch) -> None:
    user = cast("Any", SimpleNamespace(identifier="one", min_paint_charges=10))
    events: list[PaintSnapshot] = []
    worker = session.UserSession(user, on_progress=events.append)
    closed = False

    @asynccontextmanager
    async def create(_user: Any, **_kwargs: object) -> AsyncGenerator[UserContext]:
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
    assert events[-1].phase is PaintPhase.STOPPED
    assert events[-1].deadline is None
