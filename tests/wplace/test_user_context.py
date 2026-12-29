import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Literal, cast
from unittest.mock import AsyncMock, Mock

import anyio
import pytest

import app.wplace.page.context as context_module
from app.exception import TokenExpired
from app.schemas import UserConfig, WplaceCredentials
from app.wplace.album import AlbumConfig, task
from app.wplace.album.progress import AlbumStatus, RunPhase, UserRunSnapshot
from app.wplace.page import UserContext
from app.wplace.session import UserSession

_USER_INFO = json.dumps(
    {
        "charges": {"cooldownMs": 2_000, "count": 30, "max": 100},
        "droplets": 0,
        "extraColorsBitmap": 0,
        "flagsBitmap": "",
        "id": 123,
        "level": 1,
        "name": "Painter",
        "pixelsPainted": 0,
        "timeoutUntil": "2026-01-01T00:00:00Z",
    }
)
_PROFILE_COOKIE = {"name": "cf_clearance", "domain": ".wplace.live", "path": "/", "value": "profile-secret"}


@pytest.fixture
def browser(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    browser = SimpleNamespace(
        pages=[],
        modes=[],
        closed=False,
        cookies=AsyncMock(return_value=[]),
        add_cookies=AsyncMock(),
        add_init_script=AsyncMock(),
        response=SimpleNamespace(text=AsyncMock(return_value=_USER_INFO)),
        save=Mock(return_value=True),
        log=Mock(),
    )

    async def new_page() -> SimpleNamespace:
        page = SimpleNamespace(context=browser, goto=AsyncMock(return_value=browser.response))
        page.close = AsyncMock(side_effect=lambda: browser.pages.remove(page))
        browser.pages.append(page)
        return page

    @asynccontextmanager
    async def launch(*, headless: bool, **_kwargs: object) -> AsyncGenerator[SimpleNamespace]:
        browser.modes.append(headless)
        try:
            yield browser
        finally:
            browser.closed = True

    browser.new_page = new_page
    monkeypatch.setattr(context_module, "get_persistent_context", launch)
    monkeypatch.setattr(context_module, "user_logger", lambda _: browser.log)
    monkeypatch.setattr(UserContext, "notify_open_browser", AsyncMock())
    monkeypatch.setattr(context_module.UsersConfig, "update_credentials", browser.save)
    return browser


def _user(clearance: str | None = "config-secret") -> UserConfig:
    credentials = WplaceCredentials.model_validate({"token": "login-secret", "cf_clearance": clearance})
    return cast("UserConfig", SimpleNamespace(identifier="test-user", credentials=credentials))


@pytest.mark.parametrize("combined", [False, True])
def test_paint_login_publishes_verified_identity_before_album(
    browser: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, combined: bool
) -> None:
    snapshots: list[UserRunSnapshot] = []
    worker = UserSession(_user(), AlbumConfig() if combined else None, on_progress=snapshots.append)
    monkeypatch.setattr(task, "active", lambda: True)
    monkeypatch.setattr(task, "run_cycle", AsyncMock(return_value=None))

    async def paint(context: UserContext, *, first_cycle: bool) -> Literal["finished"]:
        assert first_cycle
        await worker.painter.get_user_info(context)
        assert snapshots[-1].phase is RunPhase.PAINTING
        assert snapshots[-1].album_user_id == 123
        assert snapshots[-1].album_status is (AlbumStatus.PENDING if combined else AlbumStatus.INACTIVE)
        return "finished"

    monkeypatch.setattr(worker.painter, "run_cycle", paint)
    anyio.run(worker.run)
    assert browser.closed
    assert not any(snapshot.album_cycle_completed for snapshot in snapshots)


def test_first_fetch_and_subsequent_page_share_one_visible_profile(browser: SimpleNamespace) -> None:
    user = _user()
    original = user.credentials
    browser.cookies.return_value = [_PROFILE_COOKIE | {"expires": 4_102_444_800}]

    async def run() -> None:
        async with UserContext.create(user) as context:
            assert (await context.fetch_user_info()).id == 123
            assert browser.modes == [False]
            assert not browser.closed
            assert len(browser.pages) == 1
            async with context.new_page() as page:
                assert page.context is browser
                assert browser.modes == [False]
        assert browser.closed

    anyio.run(run)
    assert [cookie["name"] for cookie in browser.add_cookies.await_args.args[0]] == ["j"]
    assert user.credentials.cf_clearance is not None
    assert user.credentials.cf_clearance.get_secret_value() == "profile-secret"
    browser.save.assert_called_once_with(user.identifier, user.credentials, expected=original)
    output = str(browser.log.mock_calls)
    assert "setup_source=profile" in output
    assert "domain=.wplace.live, path=/, partitioned=False" in output
    assert "expires_in=" in output
    assert "matches=False" in output
    assert "secret" not in output


@pytest.mark.parametrize(
    ("existing", "configured", "names", "diagnostic"),
    [
        ([], None, ["j"], "setup_source=none"),
        ([], "config-secret", ["j", "cf_clearance"], "setup_source=config"),
        ([_PROFILE_COOKIE | {"expires": 1}], "config-secret", ["j", "cf_clearance"], "ignored=expired"),
        ([_PROFILE_COOKIE | {"value": ""}], None, ["j"], "ignored=empty value"),
        ([_PROFILE_COOKIE | {"path": "/me"}], None, ["j"], "ignored=non-root path"),
        ([_PROFILE_COOKIE | {"expires": -1}], "profile-secret", ["j"], "writeback skipped: matches configuration"),
        ([_PROFILE_COOKIE | {"domain": "backend.wplace.live"}], "config-secret", ["j"], "writeback skipped: domain"),
        ([_PROFILE_COOKIE | {"partitionKey": "https://secret.test"}], None, ["j"], "writeback skipped: partitioned"),
    ],
)
def test_setup_preserves_cookie_scope(
    browser: SimpleNamespace,
    existing: list[dict[str, object]],
    configured: str | None,
    names: list[str],
    diagnostic: str,
) -> None:
    browser.cookies.return_value = existing
    user = _user(configured)

    async def run() -> None:
        async with UserContext.create(user) as context:
            await context.fetch_user_info()

    anyio.run(run)
    assert [cookie["name"] for cookie in browser.add_cookies.await_args.args[0]] == names
    browser.save.assert_not_called()
    output = str(browser.log.mock_calls)
    assert diagnostic in output
    assert "secret" not in output


@pytest.mark.parametrize("committed", [True, False])
def test_refresh_only_publishes_committed_cookies(browser: SimpleNamespace, committed: bool) -> None:
    user = _user()
    original = user.credentials
    browser.cookies.side_effect = [[], [_PROFILE_COOKIE, {"name": "j", "value": "changed"}]]
    browser.save.return_value = committed

    async def run() -> None:
        async with UserContext.create(user) as context:
            await context.fetch_user_info()

    anyio.run(run)
    updated = WplaceCredentials.model_validate({"token": "changed", "cf_clearance": "profile-secret"})
    browser.save.assert_called_once_with(user.identifier, updated, expected=original)
    if committed:
        assert user.credentials == updated
    else:
        assert browser.save.call_args.kwargs["expected"] is original
        assert user.credentials is original
    outcome = "saved" if committed else "skipped: user removed or credentials changed"
    assert f"cf_clearance writeback {outcome}" in str(browser.log.mock_calls)


def test_rejected_user_response_does_not_replace_credentials(browser: SimpleNamespace) -> None:
    user = _user()
    original = user.credentials
    browser.cookies.side_effect = [[], [_PROFILE_COOKIE, {"name": "j", "value": "changed"}]]
    browser.response.text.return_value = '{"status":401}'
    identities: list[int] = []

    async def run() -> None:
        async with UserContext.create(user) as context:
            context.on_login = identities.append
            await context.fetch_user_info()

    with pytest.raises(TokenExpired):
        anyio.run(run)
    assert not identities
    assert browser.closed
    assert user.credentials is original
    browser.save.assert_not_called()
    assert "writeback skipped: invalid /me response" in str(browser.log.mock_calls)


def test_clearance_diagnostics_separate_value_changes_from_expiry_and_token_updates(browser: SimpleNamespace) -> None:
    first = _PROFILE_COOKIE | {"partitionKey": "https://secret.test", "expires": 4_102_444_800}
    browser.cookies.side_effect = [
        [first],
        [first | {"expires": 4_102_445_000}],
        [first | {"value": "rotated-secret"}, {"name": "j", "value": "new-login-secret"}],
        [],
        [first],
    ]

    async def run() -> None:
        async with UserContext.create(_user()) as context:
            for _ in range(4):
                await context.fetch_user_info()

    anyio.run(run)
    messages = [call.args[0] for call in browser.log.debug.call_args_list]
    observations = [msg for msg in messages if "value_change=" in msg]
    assert [msg.split("value_change=")[1] for msg in observations] == ["unchanged", "changed", "removed", "appeared"]
    assert "partitioned=True" in observations[0]
    assert "matches=False" in observations[0]
    assert "matches=False" in observations[1]
    assert "cf_clearance writeback skipped: no eligible cookie" in messages
    assert "cf_clearance writeback saved" not in messages
    assert "secret" not in str(browser.log.mock_calls)


def test_clearance_write_failure_logs_no_credentials_and_propagates(browser: SimpleNamespace) -> None:
    browser.cookies.return_value = [_PROFILE_COOKIE]
    browser.save.side_effect = PermissionError("locked")
    identities: list[int] = []

    async def run() -> None:
        async with UserContext.create(_user()) as context:
            context.on_login = identities.append
            await context.fetch_user_info()

    with pytest.raises(PermissionError, match="locked"):
        anyio.run(run)
    assert identities == [123]
    output = str(browser.log.mock_calls)
    assert "cf_clearance writeback failed: storage error" in output
    assert "secret" not in output
