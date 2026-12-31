import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Literal, cast
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

import app.wplace.page.context as context_module
import app.wplace.page.window as window_module
import app.wplace.paint as paint_module
from app.const import assets
from app.exception import ElementNotFound, PaintRequestFailed, RetryableError, ShouldQuit, TokenExpired
from app.schemas import PaintInputMode, UserConfig, WplaceCredentials, WplacePixelCoords
from app.wplace.album import AlbumConfig, task
from app.wplace.album.progress import AlbumStatus, RunPhase, UserRunSnapshot
from app.wplace.page import UserContext, WplacePage
from app.wplace.page.page import PAINT_OPEN_SELECTOR, PAINT_REQUEST_URL
from app.wplace.paint_input.common import Pixel
from app.wplace.script_data import ModuleReference, PaintBatch, ResolvedJs, ScriptModules, SubmitModules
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
        browser=None,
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


def test_window_capture_follows_minimization_and_releases_on_cancellation(
    browser: SimpleNamespace, window: SimpleNamespace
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
                async with context.open_user_page(_batch(), _resolved_js()) as batch:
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
            window.detach.assert_awaited_once()
            assert batch.page not in browser.pages

    anyio.run(run)


def test_request_between_minimized_batches_does_not_open_or_activate_a_tab(
    browser: SimpleNamespace, window: SimpleNamespace
) -> None:
    async def run() -> None:
        spare = await browser.new_page()
        spare.url = "about:blank"
        browser.new_page = AsyncMock(wraps=browser.new_page)
        window.state = "minimized"
        async with UserContext.create(_user()) as context:
            async with context.open_user_page(_batch(), _resolved_js()) as first:
                assert window.actions[0][0] == "Page.startScreencast"
                await _submit(first)
            assert window.actions[-1][0] == "Page.stopScreencast"
            assert (await context.fetch_user_info()).id == 123
            assert spare.goto.await_args.args == ("about:blank",)
            async with context.open_user_page(_batch(), _resolved_js()) as second:
                assert second.page is first.page
                assert window.actions[-1][0] == "Page.startScreencast"
                await _submit(second)
            browser.new_page.assert_awaited_once()
            browser.pages[-1].bring_to_front.assert_not_awaited()
            assert window.detach.await_count == 2
            spare.url = "https://example.org/"
            async with context.request_page() as request:
                assert request is not spare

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


@pytest.mark.parametrize("failure", ["attach", "query", "cleanup"])
def test_window_failure_does_not_mask_submission_outcome(
    browser: SimpleNamespace, window: SimpleNamespace, failure: str
) -> None:
    error = PlaywrightError("CDP unavailable")
    if failure == "attach":
        browser.new_cdp_session.side_effect = error
    elif failure == "query":
        window.send = AsyncMock(side_effect=error)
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
        browser.new_page = AsyncMock(return_value=page)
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


def test_missing_initial_canvas_discards_page_before_map_import(browser: SimpleNamespace) -> None:
    async def run() -> None:
        page = await browser.new_page()
        browser.new_page = AsyncMock(return_value=page)

        async def wait_for(selector: str, **_kwargs: object) -> None:
            if selector == ".maplibregl-canvas":
                raise PlaywrightTimeout("Map canvas never mounted")

        page.wait_for_selector.side_effect = wait_for
        async with UserContext.create(_user()) as context:
            with pytest.raises(ElementNotFound, match="Map canvas"):
                async with context.open_user_page(_batch(), _resolved_js()):
                    pytest.fail("Input must not start without a map canvas")
            page.evaluate.assert_not_awaited()
            page.close.assert_awaited_once()
            assert not any(page.listeners.values())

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
            assert not any(page.listeners.values())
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
            assert not any(page.listeners.values())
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

    async def run() -> None:
        async with UserContext.create(user) as context:
            assert await painter.run_cycle(context, first_cycle=False) == "continue"
            assert (await painter.get_user_info(context)).charges.count == 29
            [old_page] = discarded
            old_page.close.assert_awaited_once()
            async with context.open_user_page(_batch(), _resolved_js()) as fresh:
                assert fresh.page is not old_page
                await _submit(fresh)

    anyio.run(run)


def test_cancellation_during_panel_cleanup_propagates_and_discards_page(browser: SimpleNamespace) -> None:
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
            page.close.assert_awaited_once()
            assert not any(page.listeners.values())

    anyio.run(run)


def test_document_replacement_during_open_retries_only_a_fresh_page(browser: SimpleNamespace) -> None:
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
                assert fresh.page is not old_page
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
            page.close.assert_awaited_once()

    anyio.run(run)


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("closed", [False, True])
def test_document_loss_after_dispatch_never_replays_or_reuses_the_page(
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
            assert all(tab is not page for tab in browser.pages)
            assert not any(page.listeners.values())

    anyio.run(run)


@pytest.mark.parametrize("failure", ["position", "cancel", "response", "missing_success"])
def test_failed_batch_discards_its_page_and_listeners(browser: SimpleNamespace, failure: str) -> None:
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
            assert not any(page.listeners.values())
            assert all(tab is not page for tab in browser.pages)
            async with context.open_user_page(batch, resolved) as retry:
                assert retry.page is not page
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
                assert next_page.page is not page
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
