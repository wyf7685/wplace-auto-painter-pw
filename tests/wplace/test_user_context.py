import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import anyio
import pytest

import app.wplace.page.context as context_module
from app.const import assets
from app.exception import PaintRequestFailed, TokenExpired
from app.schemas import UserConfig, WplaceCredentials, WplacePixelCoords
from app.wplace.page import UserContext
from app.wplace.page.page import PAINT_REQUEST_URL
from app.wplace.script_data import ModuleReference, ScriptData, ScriptModules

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
        listeners: dict[str, set] = {}
        page = SimpleNamespace(
            context=browser,
            goto=AsyncMock(return_value=browser.response),
            url="https://wplace.live/",
            is_closed=Mock(return_value=False),
            add_init_script=AsyncMock(),
            bring_to_front=AsyncMock(),
            wait_for_selector=AsyncMock(),
            evaluate=AsyncMock(),
            listeners=listeners,
            on=lambda event, fn: listeners.setdefault(event, set()).add(fn),
            remove_listener=lambda event, fn: listeners[event].remove(fn),
        )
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


_TILE_CORNER = WplacePixelCoords(602, 769, 999, 999)


def _batch(channel: str, *, version: str = "1.2.3", location: WplacePixelCoords = _TILE_CORNER) -> ScriptData:
    ref = ModuleReference(export_name="state", module_path="https://wplace.live/state.js")
    return ScriptData(
        channel_id=channel,
        paint_args=[((1, 2), (3, 4), 5)],
        location=location,
        modules=ScriptModules(painter=ref, worker=ref, season=ref, map_state=ref),
        patch_version=version,
    )


def _emit(page: SimpleNamespace, event: str, message: object) -> None:
    for callback in page.listeners[event]:
        callback(message)


def test_reuse_survives_user_info_fetch_but_isolates_batch_and_context(browser: SimpleNamespace) -> None:
    async def run() -> None:
        user = _user()
        async with UserContext.create(user) as context:
            first_data = _batch("first")
            async with context.open_user_page(first_data) as first:
                page = browser.pages[0]
                old_request = Mock(url=PAINT_REQUEST_URL, method="POST")
                _emit(page, "request", old_request)
                _emit(page, "console", SimpleNamespace(text="first submit-success 0"))
                assert first.challenge_finished.is_set()
            assert not any(page.listeners.values())
            await context.fetch_user_info()
            # Cross both tile boundaries without changing the submitted pixels.
            second_data = _batch("second", location=first_data.location.offset(1, 1))
            async with context.open_user_page(second_data) as second:
                assert second.page is page
                assert not second.challenge_finished.is_set()
                assert second.submit_bridge_selector == "#bridge-second"
                _emit(page, "console", SimpleNamespace(type="log", text="first submit-success 2"))
                with pytest.raises(PaintRequestFailed, match="did not report success"):
                    second.ensure_submit_succeeded()
                stale = SimpleNamespace(url=PAINT_REQUEST_URL, request=old_request, status=401, ok=False, headers={})
                _emit(page, "response", stale)
                _emit(page, "console", SimpleNamespace(text="second submit-success 1"))
            assert not any(page.listeners.values())
            assert page.goto.await_args.args[0] == first_data.location.to_share_url(zoom=15)
            assert page.goto.await_count == 1
            moves = [call.args[1] for call in page.evaluate.await_args_list if call.args[0] == assets.position_map()]
            assert [move["jump"] for move in moves] == [False, True]
            for move, data in zip(moves, (first_data, second_data), strict=True):
                lat, lng = data.location.to_lat_lon()
                assert move["location"] == {"lat": lat, "lng": lng, "zoom": 15}
            batches = [call.args[1] for call in page.evaluate.await_args_list if call.args[0] == assets.paint_btn()]
            assert [batch["channelId"] for batch in batches] == ["first", "second"]
            assert all("location" not in batch for batch in batches)
        async with UserContext.create(user) as another, another.open_user_page(_batch("new")) as fresh:
            assert fresh.page is not page
            _emit(browser.pages[0], "console", SimpleNamespace(text="new submit-success 1"))

    anyio.run(run)


@pytest.mark.parametrize("failure", ["position", "cancel", "response", "missing_success"])
def test_failed_batch_discards_its_page_and_listeners(browser: SimpleNamespace, failure: str) -> None:
    async def run() -> None:
        async with UserContext.create(_user()) as context:
            async with context.open_user_page(_batch("first")):
                page = browser.pages[0]
                _emit(page, "console", SimpleNamespace(text="first submit-success 1"))
            if failure == "position":
                page.evaluate.side_effect = TimeoutError("Map idle timed out")
                with pytest.raises(TimeoutError, match="Map idle"):
                    async with context.open_user_page(_batch("failed")):
                        pytest.fail("Unpositioned input must not start")
            elif failure == "cancel":
                with anyio.CancelScope() as scope:
                    async with context.open_user_page(_batch("failed")):
                        scope.cancel()
                        await anyio.lowlevel.checkpoint()
                assert scope.cancelled_caught
            elif failure == "response":

                async def receive_failure() -> None:
                    async with context.open_user_page(_batch("failed")):
                        request = Mock(url=PAINT_REQUEST_URL, method="POST")
                        _emit(page, "request", request)
                        response = SimpleNamespace(
                            url=PAINT_REQUEST_URL, request=request, status=401, ok=False, headers={}
                        )
                        _emit(page, "response", response)

                with pytest.raises(TokenExpired):
                    await receive_failure()
            else:
                with pytest.raises(PaintRequestFailed, match="did not report success"):
                    async with context.open_user_page(_batch("failed")):
                        pass
            assert not any(page.listeners.values())
            assert all(tab is not page for tab in browser.pages)
            async with context.open_user_page(_batch("retry")) as retry:
                assert retry.page is not page
                _emit(browser.pages[0], "console", SimpleNamespace(text="retry submit-success 1"))

    anyio.run(run)


def test_patch_change_opens_a_new_document(browser: SimpleNamespace) -> None:
    async def run() -> None:
        async with UserContext.create(_user()) as context:
            async with context.open_user_page(_batch("first")):
                page = browser.pages[0]
                _emit(page, "console", SimpleNamespace(text="first submit-success 1"))
            async with context.open_user_page(_batch("next", version="1.2.4")) as batch:
                assert batch.page is not page
                _emit(browser.pages[0], "console", SimpleNamespace(text="next submit-success 1"))

    anyio.run(run)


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

    async def run() -> None:
        async with UserContext.create(user) as context:
            await context.fetch_user_info()

    with pytest.raises(TokenExpired):
        anyio.run(run)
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

    async def run() -> None:
        async with UserContext.create(_user()) as context:
            await context.fetch_user_info()

    with pytest.raises(PermissionError, match="locked"):
        anyio.run(run)
    output = str(browser.log.mock_calls)
    assert "cf_clearance writeback failed: storage error" in output
    assert "secret" not in output
