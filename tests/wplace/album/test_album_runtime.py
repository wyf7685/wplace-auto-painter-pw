import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import anyio
import pytest

from app.exception import FetchFailed, TokenExpired
from app.schemas import UserConfig, WplaceCredentials
from app.wplace import runner, session
from app.wplace.album import AlbumConfig, task
from app.wplace.album import runner as album_runner
from app.wplace.album.feedback import Feedback, recording
from app.wplace.album.feedback.model import Event
from app.wplace.album.page import ALBUM
from app.wplace.album.progress import AlbumStatus, ProgressTracker, RunPhase, UserRunSnapshot
from app.wplace.page import UserContext
from app.wplace.page import context as context_module
from app.wplace.paint import Wait


@pytest.fixture
def login(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    info = {
        "charges": {"cooldownMs": 2000, "count": 30, "max": 100},
        "droplets": 0,
        "extraColorsBitmap": 0,
        "flagsBitmap": "",
        "id": 123,
        "level": 1,
        "name": "Painter",
        "pixelsPainted": 0,
        "timeoutUntil": "2026-01-01T00:00:00Z",
    }
    user = SimpleNamespace(identifier="one", credentials=WplaceCredentials.model_validate({"token": "original"}))
    response = SimpleNamespace(status=200, body=AsyncMock(return_value=json.dumps(info).encode()))
    album = SimpleNamespace(status=200, body=AsyncMock(return_value=b'{"now": 0, "me": null}'))
    save = Mock(return_value=True)
    click = AsyncMock()
    setup = AsyncMock()
    rotated = [
        {"name": "j", "value": "rotated"},
        {"name": "cf_clearance", "domain": ".wplace.live", "path": "/", "value": "updated"},
    ]

    @asynccontextmanager
    async def expect(url: str, **_kwargs: object) -> AsyncGenerator[SimpleNamespace]:
        value = asyncio.get_running_loop().create_future()
        value.set_result(album if url == f"{ALBUM}/me" else response)
        yield SimpleNamespace(value=value)

    @asynccontextmanager
    async def launch(**_kwargs: object) -> AsyncGenerator[SimpleNamespace]:
        browser = SimpleNamespace(
            browser=None,
            cookies=AsyncMock(side_effect=[[], rotated]),
            add_cookies=setup,
            add_init_script=AsyncMock(),
            pages=[],
        )
        page = SimpleNamespace(
            context=browser,
            locator=lambda _selector: SimpleNamespace(click=click),
            set_default_timeout=Mock(),
            expect_response=expect,
            goto=AsyncMock(),
            is_closed=Mock(return_value=False),
            close=AsyncMock(),
        )
        browser.new_page = AsyncMock(return_value=page)
        yield browser

    monkeypatch.setattr(task, "datetime", SimpleNamespace(now=lambda _zone: task.START))
    monkeypatch.setattr(context_module, "get_persistent_context", launch)
    monkeypatch.setattr(UserContext, "notify_open_browser", AsyncMock())
    monkeypatch.setattr(context_module.UsersConfig, "update_credentials", save)

    async def cycle(*, initial: bool = True) -> None:
        async with UserContext.create(cast("UserConfig", user)) as context:
            await task.run_cycle(context, AlbumConfig(), combined=True, initial=initial)

    return SimpleNamespace(user=user, response=response, save=save, click=click, setup=setup, cycle=cycle)


def test_standalone_login_confirms_identity_before_membership(
    login: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(album_runner, "datetime", SimpleNamespace(now=lambda _zone: task.START))
    snapshots: list[UserRunSnapshot] = []
    tracker = ProgressTracker("one", snapshots.append, album=True)
    anyio.run(lambda: album_runner._run_user(login.user, AlbumConfig(), once=True, progress=tracker))
    verified = next(snapshot for snapshot in snapshots if snapshot.album_user_id is not None)
    assert verified.album_user_id == 123
    assert verified.album_status is AlbumStatus.PENDING
    assert snapshots[-1].album_status is AlbumStatus.NOT_JOINED
    assert snapshots[-1].album_user_id == 123


def test_album_login_carries_rotated_credentials_into_next_profile(login: SimpleNamespace) -> None:
    original = login.user.credentials

    async def run() -> None:
        await login.cycle()
        await login.cycle(initial=False)

    anyio.run(run)
    login.save.assert_called_once_with("one", login.user.credentials, expected=original)
    assert login.click.await_count == 2
    assert {c["name"]: c["value"] for c in login.setup.await_args.args[0]} == {
        "j": "rotated",
        "cf_clearance": "updated",
    }


def test_feedback_uses_verified_identity_despite_renames_and_rotation(login: SimpleNamespace, tmp_path: Path) -> None:
    path = tmp_path / "feedback.zip"
    sink = Feedback(tmp_path / "feedback", lambda _: None)
    try:
        sink.set_enabled(True)
        with recording(sink, "combined"):
            anyio.run(login.cycle)
            login.user.identifier = "private-alias"
            anyio.run(lambda: login.cycle(initial=False))
        sink.export(path)
        expected = sink.anonymize(123)
    finally:
        sink.close()
    with ZipFile(path) as archive:
        data = archive.read("events.jsonl")
        for value in (b"rotated", b"private-alias", b"Painter", b"cf_clearance", b"original"):
            assert value not in data
    events = [Event.model_validate_json(line) for line in data.splitlines()]
    cycles = [event for event in events if event.event == "cycle_started"]
    assert expected is not None
    assert [event.account_id for event in cycles] == [expected, expected]
    assert cycles[0].cycle_id != cycles[1].cycle_id
    assert [event.reason for event in events if event.event == "scheduled"] == ["not_joined", "not_joined"]


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [(401, "", TokenExpired), (200, '{"status":401}', TokenExpired), (200, "{}", FetchFailed), (503, "", RuntimeError)],
)
def test_album_login_failure_never_writes_or_opens_album(
    login: SimpleNamespace, status: int, body: str, error: type[Exception]
) -> None:
    original = login.user.credentials
    login.response.status = status
    login.response.body.return_value = body.encode()
    with pytest.raises(error):
        anyio.run(login.cycle)
    login.save.assert_not_called()
    login.click.assert_not_awaited()
    assert login.user.credentials is original


@pytest.mark.parametrize("finished", [True, False])
@pytest.mark.parametrize("fatal", [True, False])
def test_combined_failure_route_is_known_at_first_error(
    monkeypatch: pytest.MonkeyPatch, *, finished: bool, fatal: bool
) -> None:
    snapshots: list[UserRunSnapshot] = []
    failures: list[str] = []
    user = SimpleNamespace(identifier="one")
    paints = AsyncMock(side_effect=["finished"] if finished else [Wait(wake_at=2), "finished"])
    clock = SimpleNamespace(now=1.0)

    async def sleep(delay: float) -> None:
        clock.now += delay

    monkeypatch.setattr(runner.UsersConfig, "load", lambda: SimpleNamespace(users=[user]))
    monkeypatch.setattr(runner, "is_album_active", lambda: True)
    monkeypatch.setattr(task, "active", lambda: True)
    monkeypatch.setattr(session, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(session.anyio, "sleep", sleep)
    monkeypatch.setattr(session.Painter, "run_cycle", paints)
    monkeypatch.setattr(task, "run_cycle", AsyncMock(side_effect=TokenExpired() if fatal else TimeoutError()))
    assert not anyio.run(lambda: runner.setup_paint(failures.append, album=AlbumConfig(), on_progress=snapshots.append))
    first_error = next(s for s in snapshots if s.phase is RunPhase.ERROR)
    assert first_error.isolated_album_failure is not fatal
    assert failures == (["one"] if fatal else [])
    assert paints.await_count == (1 if finished or fatal else 2)
    assert snapshots[-1].phase is RunPhase.ERROR
    assert snapshots[-1].album_status is AlbumStatus.ERROR
    assert snapshots[-1].paint_at is None
