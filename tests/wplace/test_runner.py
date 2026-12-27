import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import anyio
import loguru
import pytest

import app.wplace.paint as paint_module
import app.wplace.runner as runner_module
import app.wplace.session as session_module
from app.exception import PaintFinished, ResolveTemporarilyUnavailable, TokenExpired
from app.log import logger
from app.wplace.page import UserContext


def test_setup_paint_distinguishes_completion_from_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    user = cast("Any", SimpleNamespace(identifier="test-user"))
    monkeypatch.setattr(
        runner_module.UsersConfig,
        "load",
        staticmethod(lambda: SimpleNamespace(users=[user])),
    )

    async def run_with(error: Exception) -> bool:
        async def stop_painter(_self: paint_module.Painter, _context: UserContext, _limit: float) -> None:
            raise error

        monkeypatch.setattr(paint_module.Painter, "_run_once", stop_painter)
        return await runner_module.setup_paint()

    assert asyncio.run(run_with(PaintFinished("complete")))
    assert not asyncio.run(run_with(TokenExpired("expired")))


def test_setup_paint_reports_failure_without_stopping_other_users(monkeypatch: pytest.MonkeyPatch) -> None:
    failed_user = cast("Any", SimpleNamespace(identifier="failed-user"))
    healthy_user = cast("Any", SimpleNamespace(identifier="healthy-user"))
    monkeypatch.setattr(
        runner_module.UsersConfig,
        "load",
        staticmethod(lambda: SimpleNamespace(users=[failed_user, healthy_user])),
    )
    original_sleep = paint_module.anyio.sleep

    async def skip_stagger(delay: float) -> None:
        if delay != 30:
            await original_sleep(delay)

    monkeypatch.setattr(paint_module.anyio, "sleep", skip_stagger)

    async def exercise() -> None:
        healthy_started = anyio.Event()
        keep_healthy_running = anyio.Event()
        failure_reported = anyio.Event()
        reported_users: list[str] = []
        setup_results: list[bool] = []

        class SessionStub:
            album_failed = False

            def __init__(self, user: Any, _album: Any, **_kwargs: Any) -> None:
                self.user = user

            async def run(self) -> None:
                if self.user.identifier == "failed-user":
                    await healthy_started.wait()
                    logger.info("Resolving template")
                    raise TokenExpired("expired")
                healthy_started.set()
                try:
                    await keep_healthy_running.wait()
                finally:
                    logger.info("Closing browser")

        monkeypatch.setattr(runner_module, "UserSession", SessionStub)

        def report_failure(identifier: str) -> None:
            reported_users.append(identifier)
            failure_reported.set()

        async def run_setup() -> None:
            setup_results.append(await runner_module.setup_paint(report_failure))

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(run_setup)
            await failure_reported.wait()
            await healthy_started.wait()

            assert reported_users == ["failed-user"]
            assert setup_results == []
            task_group.cancel_scope.cancel()
        logger.info("Scheduler stopped")

    messages: list[loguru.Message] = []
    sink = logger.add(messages.append, diagnose=False)
    try:
        anyio.run(exercise)
    finally:
        logger.remove(sink)

    records = [message.record for message in messages]
    assert sorted(r["extra"]["user_id"] for r in records if r["message"] == "Starting paint loop") == [
        "failed-user",
        "healthy-user",
    ]
    for event, expected_user in (
        ("Resolving template", "failed-user"),
        ("Closing browser", "healthy-user"),
        ("Scheduler stopped", None),
    ):
        assert [r["extra"].get("user_id") for r in records if r["message"] == event] == [expected_user]
    [failure] = [r for r in records if r["message"] == "Paint loop failed"]
    assert failure["extra"]["user_id"] == "failed-user"
    assert failure["exception"] is not None
    assert failure["exception"].type is TokenExpired


def test_setup_paint_retries_shared_resolver_block_without_failing_users(monkeypatch: pytest.MonkeyPatch) -> None:
    users = [SimpleNamespace(identifier="first-user"), SimpleNamespace(identifier="second-user")]
    attempts: dict[str, int] = {}
    active_contexts: set[str] = set()
    waits: list[float] = []
    failed_users: list[str] = []
    monkeypatch.setattr(runner_module.UsersConfig, "load", lambda: SimpleNamespace(users=users))
    monkeypatch.setattr(paint_module, "time", SimpleNamespace(monotonic=lambda: 100.0))

    @asynccontextmanager
    async def context(user: Any) -> AsyncGenerator[Any]:
        active_contexts.add(user.identifier)
        try:
            yield SimpleNamespace()
        finally:
            active_contexts.remove(user.identifier)

    async def run_once(painter: paint_module.Painter, _context: UserContext, _limit: float) -> None:
        identifier = painter.user.identifier
        assert identifier in active_contexts
        attempts[identifier] = attempts.get(identifier, 0) + 1
        if attempts[identifier] == 1:
            raise ResolveTemporarilyUnavailable("chunks/limited.js", status=429, retry_at=220)
        raise PaintFinished("complete")

    async def sleep(delay: float) -> None:
        if delay != 30:
            assert not active_contexts
            waits.append(delay)
            while len(waits) < len(users):
                await anyio.lowlevel.checkpoint()
        await anyio.lowlevel.checkpoint()

    monkeypatch.setattr(session_module, "time", SimpleNamespace(monotonic=lambda: 220.0 if len(waits) == 2 else 100.0))
    monkeypatch.setattr(session_module.UserContext, "create", context)
    monkeypatch.setattr(paint_module.Painter, "_run_once", run_once)
    monkeypatch.setattr(paint_module.anyio, "sleep", sleep)

    async def run() -> None:
        with anyio.fail_after(5):
            assert await runner_module.setup_paint(failed_users.append)

    anyio.run(run)

    assert failed_users == []
    assert attempts == {"first-user": 2, "second-user": 2}
    assert waits == [120, 120]
