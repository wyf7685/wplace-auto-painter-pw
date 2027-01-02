import json
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import anyio
import loguru
import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

import app.wplace.page.context as context_module
import app.wplace.page.window as window_module
import app.wplace.paint as paint_module
from app import assets
from app.exception import ElementNotFound, FetchFailed, PaintRequestFailed, RetryableError, ShouldQuit, TokenExpired
from app.log import logger, user_logger
from app.schemas import PaintInputMode, PurchaseChargeConfig, UserConfig, WplaceCredentials, WplacePixelCoords
from app.wplace.page import UserContext, WplacePage
from app.wplace.page.page import PAINT_OPEN_SELECTOR, PAINT_REQUEST_URL
from app.wplace.paint_input.common import Pixel
from app.wplace.paint_input.space_drag_retrace import plan_space_drag_strokes
from app.wplace.progress import PaintOperation, PaintProgress, PaintSessionStats, PaintSnapshot, WaitReason
from app.wplace.script_data import ModuleReference, PaintBatch, ResolvedJs, ScriptModules, SubmitModules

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
        browser=None,
        pages=[],
        modes=[],
        closed=False,
        cookies=AsyncMock(return_value=[]),
        add_cookies=AsyncMock(),
        add_init_script=AsyncMock(),
        response=SimpleNamespace(status=200, text=AsyncMock(return_value=_USER_INFO)),
        save=Mock(return_value=True),
        log=Mock(),
    )

    async def new_page() -> SimpleNamespace:
        listeners: dict[str, set] = {}

        async def goto(url: str, **_kwargs: object) -> SimpleNamespace:
            page.url = url
            for listener in listeners.get("domcontentloaded", ()):
                listener(page)
            return browser.response

        async def evaluate(script: str, payload: object) -> object:
            if script == assets.site_request():
                body = "{}" if isinstance(payload, dict) and "product" in payload else await browser.response.text()
                return {"status": browser.response.status, "body": body, "cfMitigated": None}
            return None

        page = SimpleNamespace(
            context=browser,
            goto=AsyncMock(side_effect=goto),
            url="about:blank",
            is_closed=Mock(return_value=False),
            add_init_script=AsyncMock(),
            bring_to_front=AsyncMock(),
            wait_for_selector=AsyncMock(),
            evaluate=AsyncMock(side_effect=evaluate),
            listeners=listeners,
            on=lambda event, fn: listeners.setdefault(event, set()).add(fn),
            remove_listener=lambda event, fn: listeners[event].remove(fn),
        )

        def locator(selector: str) -> SimpleNamespace:
            if selector.endswith("button.paint-panel-action") and page.dismiss is not None:
                page.dismiss.count.return_value = 1
                return page.dismiss
            return SimpleNamespace(
                wait_for=lambda **kwargs: page.wait_for_selector(selector, **kwargs),
                count=AsyncMock(return_value=0),
                click=AsyncMock(),
                element_handle=page.bridge_handle,
            )

        page.trigger = AsyncMock(side_effect=lambda _expr, **_kwargs: _submit_success(page))
        page.bridge_handle = AsyncMock(return_value=SimpleNamespace(evaluate=page.trigger, dispose=AsyncMock()))
        page.dismiss = None
        page.locator = locator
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
            browser.pages.clear()

    browser.new_page = new_page
    monkeypatch.setattr(context_module, "get_persistent_context", launch)
    monkeypatch.setattr(context_module, "user_logger", lambda _: browser.log)
    monkeypatch.setattr(UserContext, "notify_open_browser", AsyncMock())
    monkeypatch.setattr(context_module.UsersConfig, "update_credentials", browser.save)
    return browser


def _user(clearance: str | None = "config-secret") -> UserConfig:
    credentials = WplaceCredentials.model_validate({"token": "login-secret", "cf_clearance": clearance})
    return cast("UserConfig", SimpleNamespace(identifier="test-user", credentials=credentials))


def test_first_fetch_and_paint_share_one_visible_tab(browser: SimpleNamespace) -> None:
    user = _user()
    original = user.credentials
    browser.cookies.return_value = [_PROFILE_COOKIE | {"expires": 4_102_444_800}]

    async def run() -> None:
        async with UserContext.create(user) as context:
            assert (await context.fetch_user_info()).id == 123
            [page] = browser.pages
            async with context.open_user_page(_batch(), _resolved_js()) as batch:
                assert batch.page is page
                await _submit(batch)
            assert browser.pages == [page]
            assert browser.modes == [False]
            assert not browser.closed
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


def _batch(location: WplacePixelCoords = _TILE_CORNER) -> PaintBatch:
    return PaintBatch(location=location, paint_args=[((1, 2), (3, 4), 5)])


def _resolved_js(version: str = "1.2.3", map_export: str = "state", build_version: str | None = None) -> ResolvedJs:
    def ref(name: str) -> ModuleReference:
        return ModuleReference(export_name=name, module_path="https://wplace.live/state.js")

    return ResolvedJs(
        modules=ScriptModules(
            submit=SubmitModules(painter=ref("p"), worker=ref("w"), season=ref("s")),
            map_state=ref(map_export),
        ),
        patch_version=version,
        build_version=build_version,
    )


def _assert_batch_detached(page: SimpleNamespace, context: UserContext) -> None:
    for listeners in page.listeners.values():
        assert all(callback.__self__ is context for callback in listeners)


def _emit(page: SimpleNamespace, event: str, message: object) -> None:
    for callback in page.listeners[event]:
        callback(message)


def _unauthorized_response(method: str) -> SimpleNamespace:
    request = SimpleNamespace(method=method)
    return SimpleNamespace(url=PAINT_REQUEST_URL, request=request, status=401, ok=False, headers={})


def _submit_success(page: SimpleNamespace) -> None:
    channel = page.evaluate.await_args.args[1]["channelId"]
    _emit(page, "console", SimpleNamespace(type="log", text=f"{channel} submit-success 1"))


async def _submit(batch: WplacePage) -> None:
    async with batch.open_paint_panel() as panel:
        await panel.submit()


@pytest.fixture
def window(browser: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setattr(window_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(window_module, "_POLL_INTERVAL", 0)
    browser.browser = SimpleNamespace(browser_type=SimpleNamespace(name="chromium"), version="140.0.7339.16")
    session = SimpleNamespace(state="normal", actions=[], detach=AsyncMock(), on=Mock(), remove_listener=Mock())

    async def send(method: str, params: dict | None = None) -> dict:
        if method == "Browser.getWindowForTarget":
            return {"bounds": {"windowState": session.state}}
        session.actions.append((method, params))
        return {}

    session.send = send
    browser.new_cdp_session = AsyncMock(return_value=session)
    return session


@pytest.fixture
def window_logs(browser: SimpleNamespace) -> Generator[list[loguru.Message]]:
    messages: list[loguru.Message] = []
    sink = logger.add(messages.append, colorize=True, format="{message}")
    browser.log.debug.side_effect = user_logger("test-user").debug
    try:
        yield messages
    finally:
        logger.remove(sink)


def test_window_capture_follows_minimization_and_releases_on_cancellation(
    browser: SimpleNamespace, window: SimpleNamespace, window_logs: list[loguru.Message]
) -> None:
    async def run() -> None:
        states = iter(["normal", "minimized", "minimized", "maximized", "maximized", "minimized"])
        settled = anyio.Event()
        send = window.send

        async def advance(method: str, params: dict | None = None) -> dict:
            if method == "Browser.getWindowForTarget":
                window.state = next(states, None)
                if window.state is None:
                    settled.set()
                    await anyio.sleep_forever()
            return await send(method, params)

        window.send = advance
        async with UserContext.create(_user()) as context:
            with anyio.fail_after(2), anyio.CancelScope() as scope:
                async with context.open_user_page(_batch(), _resolved_js()):
                    await settled.wait()
                    await window.on.call_args.args[1]({"sessionId": 42, "data": "discard"})
                    scope.cancel()
                    await anyio.sleep_forever()
            assert scope.cancelled_caught
            assert [action for action, _ in window.actions] == [
                "Page.startScreencast",
                "Page.stopScreencast",
                "Page.startScreencast",
                "Page.screencastFrameAck",
                "Page.stopScreencast",
            ]
            assert window.actions[-2][1] == {"sessionId": 42}
            events = [msg for msg in window_logs if msg.startswith(("Paint window state:", "Screencast "))]
            assert all("\x1b[" in msg for msg in events)
            assert [msg.record["message"] for msg in events] == [
                "Paint window state: normal",
                "Paint window state: minimized",
                "Screencast started: window minimized",
                "Paint window state: maximized",
                "Screencast stopped: window restored",
                "Paint window state: minimized",
                "Screencast started: window minimized",
                "Screencast stopped: window monitor exiting",
            ]
            window.detach.assert_awaited_once()
            _assert_batch_detached(browser.pages[0], context)

    anyio.run(run)


def test_window_state_preserves_literal_markup(window: SimpleNamespace, window_logs: list[loguru.Message]) -> None:
    window.state = r"state\<red>literal</red>"

    async def run() -> None:
        async with UserContext.create(_user()) as context, context.open_user_page(_batch(), _resolved_js()) as batch:
            await _submit(batch)

    anyio.run(run)
    [message] = [msg for msg in window_logs if msg.startswith("Paint window state:")]
    assert message.record["message"] == f"Paint window state: {window.state}"
    assert window.state in message


def test_cancellation_during_initial_window_query_releases_session(
    browser: SimpleNamespace, window: SimpleNamespace
) -> None:
    async def run() -> None:
        querying = anyio.Event()
        detached = anyio.Event()

        async def stalled_query(method: str) -> None:
            assert method == "Browser.getWindowForTarget"
            querying.set()
            with anyio.fail_after(2):
                await anyio.sleep_forever()

        async def detach() -> None:
            await anyio.lowlevel.checkpoint()
            detached.set()

        async def cancel_on_query(scope: anyio.CancelScope) -> None:
            await querying.wait()
            scope.cancel()

        window.send = stalled_query
        window.detach.side_effect = detach
        async with UserContext.create(_user()) as context:
            with anyio.fail_after(3), anyio.CancelScope() as scope:
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(cancel_on_query, scope)
                    async with context.open_user_page(_batch(), _resolved_js()):
                        pytest.fail("A cancelled window query must not start a paint batch")
            assert scope.cancelled_caught
            assert detached.is_set()
            window.remove_listener.assert_called_once_with("Page.screencastFrame", window.on.call_args.args[1])
            browser.pages[0].goto.assert_not_awaited()

    anyio.run(run)


def test_request_between_minimized_batches_does_not_open_or_activate_a_tab(
    browser: SimpleNamespace, window: SimpleNamespace
) -> None:
    async def run() -> None:
        page = await browser.new_page()
        browser.new_page = AsyncMock(wraps=browser.new_page)
        window.state = "minimized"
        async with UserContext.create(_user()) as context:
            assert (await context.fetch_user_info()).id == 123
            assert page.url == "https://backend.wplace.live/me"
            async with context.open_user_page(_batch(), _resolved_js()) as first:
                assert first.page is page
                assert window.actions[0][0] == "Page.startScreencast"
                await _submit(first)
            assert window.actions[-1][0] == "Page.stopScreencast"
            assert (await context.fetch_user_info()).id == 123
            await context.post_purchase(80, 1)
            assert (await context.fetch_user_info()).id == 123
            async with context.open_user_page(_batch(), _resolved_js()) as second:
                assert second.page is page
                assert window.actions[-1][0] == "Page.startScreencast"
                await _submit(second)
            assert page.goto.await_count == 2
            requests = [args.args[1] for args in page.evaluate.await_args_list if args.args[0] == assets.site_request()]
            assert requests == [
                {"url": "https://backend.wplace.live/me"},
                {"url": "https://backend.wplace.live/purchase", "product": {"id": 80, "amount": 1}},
                {"url": "https://backend.wplace.live/me"},
            ]
            browser.new_page.assert_not_awaited()
            page.bring_to_front.assert_not_awaited()
            assert window.detach.await_count == 2

    anyio.run(run)


def test_purchase_before_paint_uses_site_origin_and_refreshes_credentials(browser: SimpleNamespace) -> None:
    user = _user()
    original = user.credentials
    browser.cookies.side_effect = [[], [], [{"name": "j", "value": "rotated"}]]

    async def run() -> None:
        async with UserContext.create(user) as context:
            await context.fetch_user_info()
            [page] = browser.pages
            await context.post_purchase(70, 3)
            assert page.url == "https://wplace.live/"
            assert page.evaluate.await_args.args[1] == {
                "url": "https://backend.wplace.live/purchase",
                "product": {"id": 70, "amount": 3},
            }
            assert (await context.fetch_user_info()).id == 123
            assert page.goto.await_count == 2
            assert user.credentials.token.get_secret_value() == "rotated"
            browser.save.assert_called_once_with(user.identifier, user.credentials, expected=original)

    anyio.run(run)


@pytest.mark.parametrize(("status", "error"), [(401, TokenExpired), (403, FetchFailed), (503, FetchFailed)])
def test_initial_user_info_rejects_http_error_before_accepting_valid_body(
    browser: SimpleNamespace, status: int, error: type[Exception]
) -> None:
    user = _user()
    original = user.credentials
    browser.response.status = status
    browser.cookies.side_effect = [[], [{"name": "j", "value": "unverified"}]]

    async def run() -> None:
        async with UserContext.create(user) as context:
            with pytest.raises(error):
                await context.fetch_user_info()
            assert browser.pages[0].url == "https://backend.wplace.live/me"

    anyio.run(run)
    assert user.credentials is original
    browser.save.assert_not_called()


@pytest.mark.parametrize("purchase", [False, True])
@pytest.mark.parametrize(
    ("response", "error", "message"),
    [
        ({"status": 401, "body": _USER_INFO, "cfMitigated": None}, TokenExpired, "expired"),
        ({"status": 403, "body": _USER_INFO, "cfMitigated": "challenge"}, FetchFailed, "challenged by Cloudflare"),
        ({"status": 403, "body": _USER_INFO, "cfMitigated": None}, FetchFailed, "HTTP 403"),
        ({"status": "200", "body": _USER_INFO, "cfMitigated": None}, FetchFailed, None),
        ({"status": 200, "cfMitigated": None}, FetchFailed, None),
        (None, FetchFailed, None),
    ],
)
def test_failed_site_request_does_not_write_credentials(
    browser: SimpleNamespace, purchase: bool, response: object, error: type[Exception], message: str | None
) -> None:
    if message is None:
        message = "Purchase result unknown" if purchase else "User info request failed"
    browser.cookies.side_effect = [[], [{"name": "j", "value": "unverified"}]]
    user = _user()
    original = user.credentials

    async def run() -> None:
        async with UserContext.create(user) as context:
            await context.get_page()
            [page] = browser.pages
            page.url = "https://wplace.live/"
            page.evaluate = AsyncMock(return_value=response)
            request = context.post_purchase(80, 2) if purchase else context.fetch_user_info()
            with pytest.raises(error, match=message):
                await request
            page.evaluate.assert_awaited_once()
            assert user.credentials is original
            browser.save.assert_not_called()

    anyio.run(run)


@pytest.mark.parametrize(
    ("painted", "balance", "expected"),
    [
        # At t=100, midpoint jitter gives a 600s idle floor or 90% of the 160s refill after painting.
        (False, 20, paint_module.Wait(wake_at=700, reason=WaitReason.LOW_BALANCE)),
        (False, 30, paint_module.Wait(wake_at=700, reason=WaitReason.INTERVAL)),
        (True, 20, paint_module.Wait(wake_at=244, reason=WaitReason.INTERVAL)),
        (True, 30, "continue"),
    ],
)
def test_cycle_uses_post_purchase_balance_but_only_continues_after_paint(
    browser: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    painted: bool,
    balance: int,
    expected: paint_module.Wait | str,
) -> None:
    user = _user()
    user.min_paint_charges = 30
    user.auto_purchase = PurchaseChargeConfig(type="charges")
    user.selected_area = None
    painter = paint_module.Painter(user)
    monkeypatch.setattr(painter, "paint_pixels", AsyncMock(return_value=True))
    monkeypatch.setattr(paint_module, "is_token_expired", lambda _: False)
    monkeypatch.setattr(paint_module, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(paint_module, "random", SimpleNamespace(uniform=lambda low, high: (low + high) / 2))

    before = json.loads(_USER_INFO)
    before["charges"]["count"] = 10
    before["droplets"] = 500
    after = json.loads(_USER_INFO)
    after["charges"]["count"] = balance
    # A painted cycle reads the initial balance before the two readings bracketing the purchase.
    readings = [_USER_INFO] if painted else []
    browser.response.text.side_effect = [*readings, json.dumps(before), json.dumps(after)]
    events: list[PaintSnapshot] = []

    async def run() -> None:
        async with UserContext.create(user, progress=PaintProgress.create(user, events.append)) as context:
            assert await painter.run_cycle(context, first_cycle=False) == expected
            assert events[-1].stats.purchases == 1
            assert events[-1].resources is not None
            assert not events[-1].resources.pending
            assert events[-1].resources.observation.charges.count == balance

    anyio.run(run)


def test_interrupted_purchase_refreshes_balance_before_another_decision(
    browser: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _user()
    user.auto_purchase = PurchaseChargeConfig(type="charges")
    user.min_paint_charges = 50
    events: list[PaintSnapshot] = []
    progress = PaintProgress.create(user, events.append)
    painter = paint_module.Painter(user)
    monkeypatch.setattr(paint_module, "is_token_expired", lambda _: False)
    browser.response.text.side_effect = [json.dumps(json.loads(_USER_INFO) | {"droplets": 500}), _USER_INFO]

    async def run() -> None:
        async with UserContext.create(user, progress=progress) as context:
            page = await browser.new_page()
            page.evaluate.side_effect = PlaywrightError("Execution context was destroyed")
            assert isinstance(await painter.run_cycle(context, first_cycle=True), paint_module.Retry)
            page.evaluate.assert_awaited_once()
            assert page.evaluate.await_args.args[1]["product"] == {"id": 80, "amount": 1}
        interrupted = events[-1]
        assert interrupted.resources is not None
        assert interrupted.resources.pending
        assert interrupted.resources.observation.droplets == 500
        assert interrupted.stats.purchases == 0
        async with UserContext.create(user, progress=progress) as fresh:
            result = await painter.run_cycle(fresh, first_cycle=True)
            assert isinstance(result, paint_module.Wait)
            assert result.reason is WaitReason.LOW_BALANCE
            assert events[-1].resources is not None
            assert not events[-1].resources.pending
            assert events[-1].resources.observation.droplets == 0
            assert events[-1].stats.purchases == 0
            [tab] = browser.pages
            assert tab.url == "https://backend.wplace.live/me"
            tab.evaluate.assert_not_awaited()

    anyio.run(run)


@pytest.mark.parametrize("during_window_setup", [False, True])
def test_navigation_between_batches_invalidates_map_even_on_same_origin(
    browser: SimpleNamespace, window: SimpleNamespace, during_window_setup: bool
) -> None:
    async def run() -> None:
        async with UserContext.create(_user()) as context:
            async with context.open_user_page(_batch(), _resolved_js()) as first:
                await _submit(first)
            [page] = browser.pages
            if during_window_setup:
                send = window.send

                async def reload_on_first_query(method: str) -> dict:
                    window.send = send
                    assert method == "Browser.getWindowForTarget"
                    _emit(page, "domcontentloaded", page)
                    return await send(method)

                window.send = reload_on_first_query
            else:
                _emit(page, "domcontentloaded", page)
            async with context.open_user_page(_batch(), _resolved_js()) as second:
                assert second.page is page
                assert page.goto.await_count == 2
                await _submit(second)

    anyio.run(run)


@pytest.mark.parametrize(("state", "activated"), [("normal", True), ("minimized", False)])
def test_reuse_with_another_tab_respects_minimization(
    browser: SimpleNamespace, window: SimpleNamespace, state: str, activated: bool
) -> None:
    async def run() -> None:
        async with UserContext.create(_user()) as context:
            async with context.open_user_page(_batch(), _resolved_js()) as first:
                await _submit(first)
            page = browser.pages[0]
            await browser.new_page()
            window.state = state
            async with context.open_user_page(_batch(), _resolved_js()) as second:
                await _submit(second)
            assert page.bring_to_front.await_count == int(activated)

    anyio.run(run)


@pytest.mark.parametrize("failure", ["attach", "query", "stop", "cleanup"])
def test_window_failure_does_not_mask_submission_outcome(
    browser: SimpleNamespace, window: SimpleNamespace, window_logs: list[loguru.Message], failure: str
) -> None:
    error = PlaywrightError("CDP unavailable")
    if failure == "attach":
        browser.new_cdp_session.side_effect = error
    elif failure == "query":
        window.send = AsyncMock(side_effect=error)
    elif failure == "stop":
        window.state = "minimized"
        send = window.send

        async def fail_stop(method: str, params: dict | None = None) -> dict:
            if method == "Page.stopScreencast":
                raise error
            return await send(method, params)

        window.send = fail_stop
    else:
        window.state = "minimized"
        window.detach.side_effect = error

    async def run() -> None:
        async with UserContext.create(_user()) as context:
            with pytest.raises(ShouldQuit, match="result unknown"):
                async with context.open_user_page(_batch(), _resolved_js()):
                    raise ShouldQuit("result unknown")
            if failure != "attach":
                window.detach.assert_awaited_once()
            if failure == "stop":
                messages = [msg.record["message"] for msg in window_logs]
                assert "Screencast stop not confirmed during cleanup" in messages
                assert not any(msg.startswith("Screencast stopped:") for msg in messages)

    anyio.run(run)


@pytest.mark.parametrize(
    ("platform", "engine", "version", "monitor"),
    [
        ("linux", "chromium", "140.0.7339.16", False),
        ("win32", "firefox", "140.0", False),
        ("win32", "webkit", "26.0", False),
        ("win32", "chromium", "162.0.8231.0", True),
        ("win32", "chromium", "162.0.8232.0", False),
        ("win32", "chromium", "163.0.0.0", False),
    ],
)
def test_only_affected_browsers_capture_minimized_pages(
    browser: SimpleNamespace,
    window: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    engine: str,
    version: str,
    monitor: bool,
) -> None:
    monkeypatch.setattr(window_module, "sys", SimpleNamespace(platform=platform))
    browser.browser.browser_type.name = engine
    browser.browser.version = version
    window.state = "minimized"

    async def run() -> None:
        async with UserContext.create(_user()) as context, context.open_user_page(_batch(), _resolved_js()) as page:
            await _submit(page)
        assert bool(window.actions) == monitor
        assert browser.new_cdp_session.await_count == int(monitor)

    anyio.run(run)


def test_initial_page_waits_for_canvas_before_importing_map(browser: SimpleNamespace) -> None:
    async def run() -> None:
        page = await browser.new_page()
        canvas = AsyncMock()
        waiting = anyio.Event()
        mounted = anyio.Event()

        async def wait_for(selector: str, **_kwargs: object) -> AsyncMock | None:
            if selector != ".maplibregl-canvas":
                return None
            waiting.set()
            await mounted.wait()
            return canvas

        async def mount_after_opener() -> None:
            with anyio.fail_after(2):
                await waiting.wait()
            page.evaluate.assert_not_awaited()
            mounted.set()

        page.wait_for_selector.side_effect = wait_for
        async with UserContext.create(_user()) as context:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(mount_after_opener)
                async with context.open_user_page(_batch(), _resolved_js()) as first:
                    canvas.dispose.assert_awaited_once()
                    await _submit(first)
            async with context.open_user_page(_batch(), _resolved_js()) as second:
                assert second.page is page
                await _submit(second)
            canvas.dispose.assert_awaited_once()

    anyio.run(run)


def test_missing_initial_canvas_aborts_before_map_import(browser: SimpleNamespace) -> None:
    async def run() -> None:
        page = await browser.new_page()

        async def wait_for(selector: str, **_kwargs: object) -> None:
            if selector == ".maplibregl-canvas":
                raise PlaywrightTimeout("Map canvas never mounted")

        page.wait_for_selector.side_effect = wait_for
        async with UserContext.create(_user()) as context:
            with pytest.raises(ElementNotFound, match="Map canvas"):
                async with context.open_user_page(_batch(), _resolved_js()):
                    pytest.fail("Input must not start without a map canvas")
            page.evaluate.assert_not_awaited()
            page.close.assert_not_awaited()
            _assert_batch_detached(page, context)

    anyio.run(run)


def test_observation_survives_cache_hit_and_later_credential_failure(browser: SimpleNamespace) -> None:
    user = _user()
    user.min_paint_charges = 20
    events: list[PaintSnapshot] = []
    painter = paint_module.Painter(user)
    browser.cookies.side_effect = [[], [], [_PROFILE_COOKIE]]
    browser.save.side_effect = PermissionError("locked")

    async def run() -> None:
        async with UserContext.create(user, progress=PaintProgress.create(user, events.append)) as context:
            first = await painter.get_user_info(context)
            original = events[-1].resources
            assert original is not None
            assert original.observation.charges.count == 30
            assert original.observation.observed_at.utcoffset() == timedelta(0)
            assert await painter.get_user_info(context) is first
            assert events[-1].resources is original
            browser.response.text.assert_awaited_once()
            browser.response.text.return_value = json.dumps(json.loads(_USER_INFO) | {"droplets": 300})
            with pytest.raises(PermissionError):
                await context.fetch_user_info()
            assert events[-1].resources is not None
            assert events[-1].resources.observation.droplets == 300
            assert original.observation.droplets == 0
            assert "secret" not in events[-1].model_dump_json()

    anyio.run(run)
    assert [s.operation for s in events[:2]] == [PaintOperation.OPEN_BROWSER, PaintOperation.READ_ACCOUNT]


@pytest.mark.parametrize("purchase", [False, True])
def test_confirmed_side_effect_keeps_original_resources_until_fresh_identity(
    browser: SimpleNamespace, purchase: bool
) -> None:
    user = _user()
    user.min_paint_charges = 12
    events: list[PaintSnapshot] = []
    progress = PaintProgress.create(user, events.append)

    async def run() -> None:
        async with UserContext.create(user, progress=progress) as context:
            await context.fetch_user_info()
            measured = events[-1].resources
            assert measured is not None
            if purchase:
                await context.post_purchase(80, 2)
                assert events[-1].stats.purchases == 1
                assert events[-1].stats.batches == 0
            else:
                targets = [Pixel(1, 1, 5), Pixel(0, 0, 5), Pixel(2, 2, 5)]
                assert sum(map(len, plan_space_drag_strokes(targets))) > len(targets)
                batch = paint_module._construct_paint_batch(_TILE_CORNER, targets)
                async with context.open_user_page(batch, _resolved_js()) as current:
                    [page] = browser.pages
                    await _submit(current)
                    _submit_success(page)
                stats = events[-1].stats
                assert stats.batches == 1
                assert stats.pixels == stats.last_pixels == len(targets)
                assert stats.last_at is not None
                assert stats.purchases == 0
            browser.response.text.return_value = "not-json"
            with pytest.raises(FetchFailed):
                await context.fetch_user_info()
            stale = events[-1].resources
            assert stale is not None
            assert stale.pending
            assert stale.observation == measured.observation
            assert not measured.pending
            progress.waiting(WaitReason.RETRY, 123)
            assert events[-1].stats.retries == 1
            browser.response.text.return_value = json.dumps(json.loads(_USER_INFO) | {"id": 999, "name": "new"})
            await context.fetch_user_info()
            new = events[-1]
            assert new.resources is not None
            assert new.resources.observation.id == 999
            assert not new.resources.pending
            assert new.stats == PaintSessionStats()

    anyio.run(run)


@pytest.mark.parametrize("missing_bridge", [False, True])
def test_progress_does_not_confirm_input_http_or_challenge_completion(
    browser: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, missing_bridge: bool
) -> None:
    user = _user()
    user.min_paint_charges = 10
    events: list[PaintSnapshot] = []
    monkeypatch.setattr("app.wplace.page.page.toast.notify", Mock())

    async def run() -> None:
        async with UserContext.create(user, progress=PaintProgress.create(user, events.append)) as context:
            await context.fetch_user_info()

            async def dispatch() -> None:
                async with context.open_user_page(_batch(), _resolved_js()) as current:
                    [page] = browser.pages
                    if missing_bridge:
                        page.bridge_handle.side_effect = PlaywrightTimeout("missing")
                    else:

                        async def challenge(_expression: str) -> None:
                            assert events[-1].operation is PaintOperation.SUBMIT
                            assert events[-1].resources is not None
                            assert events[-1].resources.pending
                            response = SimpleNamespace(status=403, headers={"cf-mitigated": "challenge"})
                            current._handle_paint_response(cast("Any", response), {})
                            assert events[-1].operation is PaintOperation.VERIFY
                            await current._read_paint_response(cast("Any", SimpleNamespace(ok=True, status=200)))
                            current._finish_challenge("challenge ended")

                        page.trigger.side_effect = challenge
                    await _submit(current)

            with pytest.raises(ElementNotFound if missing_bridge else PaintRequestFailed):
                await dispatch()
            assert events[-1].resources is not None
            assert events[-1].resources.pending is not missing_bridge
            assert all(s.stats.batches == s.stats.pixels == 0 for s in events)

    anyio.run(run)


def test_reuse_survives_user_info_fetch_but_isolates_batch_and_context(browser: SimpleNamespace) -> None:
    async def run() -> None:
        user = _user()
        async with UserContext.create(user) as context:
            first_data = _batch()
            async with context.open_user_page(first_data, _resolved_js()) as first:
                page = browser.pages[0]
                old_channel = page.evaluate.await_args.args[1]["channelId"]
                await _submit(first)
                assert first.challenge_finished.is_set()
            _assert_batch_detached(page, context)
            await context.fetch_user_info()
            # Cross both tile boundaries without changing the submitted pixels.
            second_data = _batch(location=first_data.location.offset(1, 1))
            async with context.open_user_page(second_data, _resolved_js()) as second:
                assert second.page is page
                page.bring_to_front.assert_not_awaited()
                assert not second.challenge_finished.is_set()
                channel = page.evaluate.await_args.args[1]["channelId"]
                assert second.submit_bridge_selector == f"#bridge-{channel}"
                _emit(page, "console", SimpleNamespace(type="log", text=f"{old_channel} submit-success 2"))
                with pytest.raises(PaintRequestFailed, match="did not report success"):
                    second.ensure_submit_succeeded()
                _emit(page, "response", _unauthorized_response("OPTIONS"))
                await second.wait_for_paint_responses()
                await _submit(second)
            _assert_batch_detached(page, context)
            assert page.goto.await_args.args[0] == first_data.location.to_share_url(zoom=15)
            assert page.goto.await_count == 1
            moves = [call.args[1] for call in page.evaluate.await_args_list if call.args[0] == assets.position_map()]
            assert [move["jump"] for move in moves] == [False, True]
            submits = [call.args[1] for call in page.evaluate.await_args_list if call.args[0] == assets.submit_bridge()]
            for move, payload, data in zip(moves, submits, (first_data, second_data), strict=True):
                lat, lng = data.location.to_lat_lon()
                assert move["location"] == {"lat": lat, "lng": lng, "zoom": 15}
                assert move["mapState"]["exportName"] == "state"
                assert payload.keys() == {"channelId", "paintArgs", "modules"}
                assert payload["paintArgs"] == data.paint_args
                assert payload["modules"].keys() == {"painter", "worker", "season"}
        async with UserContext.create(user) as another, another.open_user_page(first_data, _resolved_js()) as fresh:
            assert fresh.page is not page
            await _submit(fresh)

    anyio.run(run)


@pytest.mark.parametrize("next_build", ["1700000000123", "1700000000456"])
def test_reexecuting_the_same_batch_uses_a_fresh_channel(browser: SimpleNamespace, next_build: str) -> None:
    async def run() -> None:
        batch = _batch()
        async with UserContext.create(_user()) as context:
            async with context.open_user_page(batch, _resolved_js(build_version="1700000000123")) as first:
                assert "1700000000123" in str(browser.log.info.call_args_list)
                dismiss = AsyncMock()
                browser.pages[0].dismiss = dismiss
                await _submit(first)
                dismiss.click.assert_awaited_once()
            async with context.open_user_page(batch, _resolved_js(build_version=next_build)) as second:
                assert second.page is first.page
                assert second.submit_bridge_selector != first.submit_bridge_selector
                await _submit(second)

    anyio.run(run)


@pytest.mark.parametrize("failure", ["click", "detach", "opener"])
def test_cleanup_failure_keeps_paint_success_and_refreshes_user_info(
    browser: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    user = _user()
    user.min_paint_charges = 1
    user.auto_purchase = None
    user.paint_input_mode = PaintInputMode.CLICK
    painter = paint_module.Painter(user)
    template = SimpleNamespace(get_coords=lambda: (_TILE_CORNER, _TILE_CORNER))
    selection = template, [SimpleNamespace(name="black")]
    monkeypatch.setattr(painter, "select_paint_color", AsyncMock(return_value=selection))
    monkeypatch.setattr(painter, "prepare_pixels", AsyncMock(return_value=[Pixel(0, 0, 5)]))
    monkeypatch.setattr(paint_module, "is_token_expired", lambda _: False)
    monkeypatch.setattr(paint_module, "resolve_js", AsyncMock(return_value=_resolved_js()))
    monkeypatch.setattr(paint_module, "anyio", SimpleNamespace(sleep=AsyncMock()))
    discarded = []

    async def prepare_panel(*_args: object) -> None:
        page = browser.pages[0]
        discarded.append(page)
        page.dismiss = AsyncMock()
        if failure == "click":
            page.dismiss.click.side_effect = PlaywrightError("Detached button")
        else:
            target = ".paint-panel" if failure == "detach" else PAINT_OPEN_SELECTOR

            async def wait_for(selector: str, **_kwargs: object) -> None:
                if selector == target:
                    raise PlaywrightTimeout("Panel did not settle")

            page.wait_for_selector.side_effect = wait_for

    monkeypatch.setitem(paint_module.PAINT_INPUT_HANDLERS, user.paint_input_mode, prepare_panel)
    updated = json.loads(_USER_INFO)
    updated["charges"]["count"] = 29
    browser.response.text.side_effect = [_USER_INFO, json.dumps(updated)]
    events: list[PaintSnapshot] = []

    async def run() -> None:
        async with UserContext.create(user, progress=PaintProgress.create(user, events.append)) as context:
            assert await painter.run_cycle(context, first_cycle=False) == "continue"
            assert (await painter.get_user_info(context)).charges.count == 29
            assert events[-1].resources is not None
            assert events[-1].resources.observation.charges.count == 29
            assert not events[-1].resources.pending
            assert events[-1].stats.pixels == 1
            assert {PaintOperation.CALCULATE_DIFF, PaintOperation.PREPARE_PIXELS, PaintOperation.PAINT} <= {
                event.operation for event in events
            }
            [old_page] = discarded
            old_page.dismiss = None
            old_page.wait_for_selector.side_effect = None
            async with context.open_user_page(_batch(), _resolved_js()) as fresh:
                assert fresh.page is old_page
                assert old_page.goto.await_count == 3
                await _submit(fresh)
            assert events[-1].stats.batches == 2
            assert events[-1].stats.pixels == 2
            assert browser.response.text.await_count == 2

    anyio.run(run)


def test_cancellation_during_panel_cleanup_propagates_and_invalidates_map(browser: SimpleNamespace) -> None:
    async def run() -> None:
        async with UserContext.create(_user()) as context:
            with anyio.CancelScope() as scope:

                async def cancel_click(**_kwargs: object) -> None:
                    scope.cancel()
                    await anyio.lowlevel.checkpoint()

                async with context.open_user_page(_batch(), _resolved_js()) as batch:
                    page = browser.pages[0]
                    page.dismiss = AsyncMock()
                    page.dismiss.click.side_effect = cancel_click
                    await _submit(batch)
            assert scope.cancelled_caught
            page.dismiss.click.assert_awaited_once()
            page.close.assert_not_awaited()
            _assert_batch_detached(page, context)

    anyio.run(run)


def test_document_replacement_during_open_retries_only_a_fresh_document(browser: SimpleNamespace) -> None:
    async def run() -> None:
        async with UserContext.create(_user()) as context:
            batch, resolved = _batch(), _resolved_js()

            discarded = []

            async def open_after_reload() -> None:
                async with context.open_user_page(batch, resolved) as paint_page:
                    page = browser.pages[0]
                    discarded.append(page)

                    async def reload_on_bridge_wait(selector: str, **_kwargs: object) -> None:
                        if selector == paint_page.submit_bridge_selector:
                            _emit(page, "domcontentloaded", page)
                            raise PlaywrightTimeout("Lost document")

                    page.wait_for_selector.side_effect = reload_on_bridge_wait
                    await _submit(paint_page)

            with pytest.raises(RetryableError, match="before submission"):
                await open_after_reload()
            [old_page] = discarded
            old_page.trigger.assert_not_awaited()
            async with context.open_user_page(batch, resolved) as fresh:
                assert fresh.page is old_page
                assert old_page.goto.await_count == 2
                await _submit(fresh)

    anyio.run(run)


@pytest.mark.parametrize("reloaded", [False, True])
def test_missing_bridge_before_dispatch_never_submits(browser: SimpleNamespace, reloaded: bool) -> None:
    async def run() -> None:
        async with UserContext.create(_user()) as context:
            discarded = []

            async def dispatch() -> None:
                async with context.open_user_page(_batch(), _resolved_js()) as batch:
                    page = browser.pages[0]
                    discarded.append(page)

                    async def timeout(**_kwargs: object) -> None:
                        if reloaded:
                            _emit(page, "domcontentloaded", page)
                        raise PlaywrightTimeout("Bridge did not reattach")

                    page.bridge_handle.side_effect = timeout
                    await _submit(batch)

            with pytest.raises(RetryableError if reloaded else ElementNotFound):
                await dispatch()
            [page] = discarded
            page.trigger.assert_not_awaited()
            page.close.assert_not_awaited()

    anyio.run(run)


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("closed", [False, True])
def test_document_loss_after_dispatch_never_replays_or_reuses_the_document(
    browser: SimpleNamespace, confirmed: bool, closed: bool
) -> None:
    async def run() -> None:
        async with UserContext.create(_user()) as context:
            async with context.open_user_page(_batch(), _resolved_js()) as first:
                page = browser.pages[0]
                await _submit(first)

            async def dispatch() -> None:
                async with context.open_user_page(_batch(), _resolved_js()) as current:
                    await _submit(current)

            async def interrupt_on_detach(selector: str, *, state: str, **_kwargs: object) -> None:
                if selector.startswith("#bridge-") and state == "detached":
                    if closed:
                        browser.pages.remove(page)
                        page.is_closed.return_value = True
                        _emit(page, "close", page)
                        raise PlaywrightError("Target page closed")
                    _emit(page, "domcontentloaded", page)

            page.wait_for_selector.side_effect = interrupt_on_detach
            page.trigger.reset_mock()
            if not confirmed:
                page.trigger.side_effect = None
            if confirmed:
                await dispatch()
            else:
                with pytest.raises(ShouldQuit, match="result unknown"):
                    await dispatch()
            page.trigger.assert_awaited_once()
            if closed:
                with pytest.raises(RetryableError, match="Main tab closed"):
                    await context.fetch_user_info()
                assert not browser.pages
            _assert_batch_detached(page, context)

    anyio.run(run)


@pytest.mark.parametrize("failure", ["position", "cancel", "response", "missing_success"])
def test_failed_batch_discards_its_map_and_listeners(browser: SimpleNamespace, failure: str) -> None:
    async def run() -> None:
        async with UserContext.create(_user()) as context:
            batch, resolved = _batch(), _resolved_js()
            async with context.open_user_page(batch, resolved) as first:
                page = browser.pages[0]
                await _submit(first)
            if failure == "position":
                page.evaluate.side_effect = TimeoutError("Map idle timed out")
                with pytest.raises(TimeoutError, match="Map idle"):
                    async with context.open_user_page(batch, resolved):
                        pytest.fail("Unpositioned input must not start")
            elif failure == "cancel":
                with anyio.CancelScope() as scope:
                    async with context.open_user_page(batch, resolved):
                        scope.cancel()
                        await anyio.lowlevel.checkpoint()
                assert scope.cancelled_caught
            elif failure == "response":

                async def receive_failure() -> None:
                    async with context.open_user_page(batch, resolved):
                        _emit(page, "response", _unauthorized_response("POST"))

                with pytest.raises(TokenExpired):
                    await receive_failure()
            else:
                with pytest.raises(PaintRequestFailed, match="did not report success"):
                    async with context.open_user_page(batch, resolved):
                        pass
            _assert_batch_detached(page, context)
            page.evaluate.side_effect = None
            async with context.open_user_page(batch, resolved) as retry:
                assert retry.page is page
                assert page.goto.await_count == 2
                await _submit(retry)

    anyio.run(run)


@pytest.mark.parametrize("changed", [_resolved_js(version="1.2.4"), _resolved_js(map_export="newMap")])
def test_resolver_change_opens_a_new_document(browser: SimpleNamespace, changed: ResolvedJs) -> None:
    async def run() -> None:
        async with UserContext.create(_user()) as context:
            batch, resolved = _batch(), _resolved_js()
            async with context.open_user_page(batch, resolved) as first:
                page = browser.pages[0]
                await _submit(first)
            async with context.open_user_page(batch, changed) as next_page:
                assert next_page.page is page
                assert page.goto.await_count == 2
                await _submit(next_page)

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
