import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import anyio
import loguru
import pytest
from playwright.async_api import Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeout

from app.browser.const import PLAYWRIGHT_BROWSERS_PATH
from app.const import APP_NAME_HUMAN_READABLE
from app.exception import PaintRequestFailed, RetryableError, ShouldQuit
from app.i18n import tr
from app.log import logger
from app.schemas import WplacePixelCoords
from app.utils import toast
from app.wplace.page import UserContext, WplacePage
from app.wplace.progress import NO_PROGRESS
from app.wplace.script_data import ModuleReference, PaintBatch, ResolvedJs, ScriptModules, SubmitModules


@asynccontextmanager
async def _offline_tab(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Page]:
    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(PLAYWRIGHT_BROWSERS_PATH))
    async with async_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not await anyio.Path(executable).is_file():
            pytest.skip("Playwright Chromium is not installed")
        async with await playwright.chromium.launch(executable_path=executable) as browser:
            yield await browser.new_page(offline=True)


def test_panel_cleanup_uses_only_a_unique_dismiss_action(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with _offline_tab(monkeypatch) as tab:
            context = UserContext(cast("Any", SimpleNamespace(identifier="panel-owner")))
            for candidates in (0, 1, 2):
                batch = WplacePage(context)
                batch.page = tab
                button = '<button class="paint-panel-action" aria-label="Dismiss">Dismiss</button>'
                await tab.set_content(f"""
                        <div class="disable-pinch-zoom"><div class="absolute">
                          <button><span class="paint-button-content">Open</span></button>
                        </div></div>
                        <div class="paint-panel">
                          <button class="paint-panel-action">Unrelated</button>
                          <div class="paint-layout-dismiss">
                            <button class="paint-panel-collapse">Collapse</button>
                            {button * candidates}
                          </div>
                          <span hidden id="bridge-{batch._channel_id}"></span>
                        </div>
                        <script>
                          document.querySelector('.paint-panel').onclick = event => {{
                            document.body.dataset.clicked = event.target.textContent;
                            event.currentTarget.remove();
                          }};
                        </script>
                    """)
                async with batch.open_paint_panel():
                    message = SimpleNamespace(text=f"{batch._channel_id} submit-success 1")
                    batch._on_console_log(cast("Any", message))
                    if not candidates:
                        await tab.locator(".paint-panel").evaluate("panel => panel.remove()")
                clicked = await tab.locator("body").get_attribute("data-clicked")
                assert clicked == ("Dismiss" if candidates == 1 else None)
                assert batch.reusable is (candidates < 2)

    anyio.run(run)


@pytest.fixture
def offline_map(tmp_path: Path) -> tuple[str, PaintBatch, ResolvedJs]:
    fixture = tmp_path / "map.html"
    fixture.write_text(
        """
        <div class="disable-pinch-zoom"><div class="absolute">
          <button onclick="openPanel()"><span class="paint-button-content">Open</span></button>
        </div></div>
        <template>
          <div class="paint-panel">
            <button id="color-5">Color</button>
            <button><span class="paint-button-content">Submit</span></button>
            <div class="paint-layout-dismiss">
              <button class="paint-panel-action" onclick="this.closest('.paint-panel').remove()">Close</button>
            </div>
          </div>
        </template>
        <script>
          window.historyRefs = [];
          function openPanel() {
            document.body.append(document.querySelector('template').content.cloneNode(true));
          }
        </script>
        """,
        encoding="utf-8",
    )
    module = """
        export const state = { map: {
          getCanvas: () => ({getBoundingClientRect: () => ({left: 0, top: 0})}),
          project: () => ({x: innerWidth / 2, y: innerHeight / 2}),
          getZoom: () => 15, isMoving: () => false, loaded: () => true,
          getSource: () => ({}), isSourceLoaded: () => true,
          on(_, fn) { this.idle = fn; }, off() { this.idle = null; }, jumpTo() { this.idle(); }
        }};
        export const season = 0;
        export const painter = { async paint(pixels) {
          if (window.challenge) await window.challenge.promise;
          if (window.reloadDuringSubmit) {
            sessionStorage.attempts = Number(sessionStorage.attempts || 0) + 1;
            location.reload();
            return new Promise(() => {});
          }
          window.historyRefs.push(new WeakRef(pixels[0].tile));
          return { chargesRecovered: 0 };
        }};
        export function worker() {}
    """

    def ref(name: str) -> ModuleReference:
        return ModuleReference(module_path=f"data:text/javascript,{module}", export_name=name)

    submit = SubmitModules(painter=ref("painter"), worker=ref("worker"), season=ref("season"))
    resolved = ResolvedJs(modules=ScriptModules(submit=submit, map_state=ref("state")), patch_version="1.0.0")
    batch = PaintBatch(location=WplacePixelCoords(1, 2, 3, 4), paint_args=[((1, 2), (3, 4), 5)])
    return fixture.as_uri(), batch, resolved


def test_reused_document_releases_bridges_and_invalidates_batches_on_reload(
    monkeypatch: pytest.MonkeyPatch, offline_map: tuple[str, PaintBatch, ResolvedJs]
) -> None:
    url, batch, resolved = offline_map

    async def run() -> None:
        context = UserContext(cast("Any", SimpleNamespace(identifier="offline")))
        async with _offline_tab(monkeypatch) as tab:
            await tab.goto(url)
            for _ in range(3):
                async with (
                    WplacePage.create(context, tab, batch, resolved, reuse=True) as current,
                    current.open_paint_panel() as panel,
                ):
                    await panel.select_color(5)
                    # The installer reattaches the same bridge after the panel replaces its controls.
                    await panel.bridge.evaluate("el => { window.historyRefs.push(new WeakRef(el)); el.remove(); }")
                    await panel.submit()
                assert current.reusable
            await tab.request_gc()
            assert await tab.evaluate("window.historyRefs.map(ref => ref.deref() === undefined)") == [True] * 6

            async def reload_before_open() -> None:
                async with WplacePage.create(context, tab, batch, resolved, reuse=True) as current:
                    await tab.reload()
                    async with current.open_paint_panel():
                        pytest.fail("An old batch cannot open a panel in a new document")

            with pytest.raises(RetryableError, match="before submission"):
                await reload_before_open()
            assert await tab.locator(".paint-panel").count() == 0

            async def reload_during_submit() -> None:
                async with (
                    WplacePage.create(context, tab, batch, resolved, reuse=True) as current,
                    current.open_paint_panel() as panel,
                ):
                    await tab.evaluate("window.reloadDuringSubmit = true")
                    await panel.submit()

            with pytest.raises(ShouldQuit, match="result unknown"):
                await reload_during_submit()
            assert await tab.evaluate("sessionStorage.attempts") == "1"

    anyio.run(run)


@pytest.fixture
def captcha_notify(monkeypatch: pytest.MonkeyPatch) -> Mock:
    notify = Mock()
    monkeypatch.setattr(toast, "notify", notify)
    return notify


@pytest.mark.parametrize("late", [False, True], ids=["initial", "grace-period"])
@pytest.mark.parametrize("outcome", ["close_tab", "close_browser", "success", "failure"])
def test_challenge_wait_ends_on_page_close_or_submit_result(
    monkeypatch: pytest.MonkeyPatch,
    offline_map: tuple[str, PaintBatch, ResolvedJs],
    captcha_notify: Mock,
    outcome: str,
    late: bool,
) -> None:
    url, batch, resolved = offline_map

    async def run() -> None:
        context = UserContext(cast("Any", SimpleNamespace(identifier="offline")))
        waiting = anyio.Event()
        async with _offline_tab(monkeypatch) as tab:
            await tab.goto(url)
            await tab.evaluate("() => { window.challenge = Promise.withResolvers(); }")

            async def submit() -> None:
                async with (
                    WplacePage.create(context, tab, batch, resolved, reuse=True) as current,
                    current.open_paint_panel() as panel,
                ):
                    wait_for = panel.bridge.wait_for

                    # Advance through the bridge timeouts without skipping the manual challenge wait.
                    delay_challenge = late

                    async def timeout(**_kwargs: object) -> None:
                        nonlocal delay_challenge
                        if delay_challenge:
                            delay_challenge = False
                            raise PlaywrightTimeout("No challenge yet")
                        monkeypatch.setattr(panel.bridge, "wait_for", wait_for)
                        response = SimpleNamespace(status=403, headers={"cf-mitigated": "challenge"})
                        current._handle_paint_response(cast("Any", response), {})
                        waiting.set()
                        raise PlaywrightTimeout("Challenge pending")

                    monkeypatch.setattr(panel.bridge, "wait_for", timeout)
                    # The close event ends the submit wait before the browser process finishes shutting down.
                    with anyio.fail_after(8):
                        await panel.submit()
                assert current.reusable

            async def finish() -> None:
                await waiting.wait()
                if outcome == "close_tab":
                    await tab.close()
                elif outcome == "close_browser":
                    browser = tab.context.browser
                    assert browser is not None
                    await browser.close()
                elif outcome == "success":
                    await tab.evaluate("window.challenge.resolve()")
                else:
                    await tab.evaluate("window.challenge.reject(new Error('Failed'))")

            with anyio.fail_after(30):
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(finish)
                    if outcome == "success":
                        await submit()
                    elif outcome == "failure":
                        with pytest.raises(PaintRequestFailed, match="Submission failed during challenge"):
                            await submit()
                    else:
                        with pytest.raises(ShouldQuit, match="closed during submission; result unknown"):
                            await submit()
            captcha_notify.assert_called_once()

    anyio.run(run)


def test_page_callback_keeps_page_owner_without_changing_dispatcher_context() -> None:
    messages: list[loguru.Message] = []

    async def exercise() -> None:
        context = UserContext(cast("Any", SimpleNamespace(identifier="page-owner")))
        page = WplacePage(context)
        with logger.contextualize(user_id="dispatcher"):
            page._on_console_log(cast("Any", SimpleNamespace(text=f"{page._channel_id} submit-success 1")))
            logger.info("Dispatch complete")

    sink = logger.add(messages.append, diagnose=False)
    try:
        anyio.run(exercise)
    finally:
        logger.remove(sink)

    records = [message.record for message in messages]
    [success] = [r for r in records if r["message"].startswith("Paint submit success")]
    [after] = [r for r in records if r["message"] == "Dispatch complete"]
    assert success["extra"]["user_id"] == "page-owner"
    assert after["extra"]["user_id"] == "dispatcher"


def test_response_classification_uses_full_body_without_logging_it(captcha_notify: Mock) -> None:
    messages: list[str] = []

    async def text() -> str:
        return "private content" + " " * 400 + "<html>"

    async def run() -> None:
        log = SimpleNamespace(debug=messages.append, warning=messages.append)
        page = WplacePage(cast("Any", SimpleNamespace(log=log, progress=NO_PROGRESS)))
        response = SimpleNamespace(ok=False, status=403, headers={}, text=text)
        await page._read_paint_response(cast("Any", response))
        captcha_notify.assert_called_once()
        assert page.has_captcha
        assert all("private content" not in message for message in messages)

    anyio.run(run)


def test_challenge_failure_logs_only_safe_browser_diagnostics(captcha_notify: Mock) -> None:
    messages: list[str] = []
    log = SimpleNamespace(debug=messages.append, warning=messages.append, error=messages.append)

    async def run() -> None:
        page = WplacePage(cast("Any", SimpleNamespace(log=log, progress=NO_PROGRESS)))
        headers = {"cf-mitigated": "challenge", "cf-ray": "0123456789abcdef-SJC"}
        page._handle_paint_response(cast("Any", SimpleNamespace(status=403, headers=headers)), {})
        captcha_notify.assert_called_once_with(
            APP_NAME_HUMAN_READABLE, tr("notification.captcha.body"), duration=toast.Duration.Long
        )
        url = "https://challenges.cloudflare.com/private?token=private"
        console = SimpleNamespace(type="warning", location={"url": url}, text="Error: 600010. private")
        page._on_console_log(cast("Any", console))
        page._on_page_error(cast("Any", SimpleNamespace(message="private")))
        console.text = "private"
        page._on_console_log(cast("Any", console))
        page._on_console_log(cast("Any", console))
        console.type = "error"
        page._on_console_log(cast("Any", console))
        assert any("code=600010" in message for message in messages)
        assert not any("code=unknown" in message for message in messages)
        page._on_request_failed(cast("Any", SimpleNamespace(url=url, failure="net::ERR_TIMED_OUT")))
        page._on_response(cast("Any", SimpleNamespace(url="https://js.hcaptcha.com/private", status=503)))
        assert not page.challenge_finished.is_set()
        page._on_console_log(cast("Any", SimpleNamespace(text=f"{page._channel_id} submit-error private")))
        assert page.challenge_finished.is_set()
        with pytest.raises(PaintRequestFailed, match="Submission failed during challenge"):
            page.raise_for_paint_error()
        page._finish_challenge("page closed")

    anyio.run(run)
    output = "\n".join(messages)
    assert "cf-ray=0123456789abcdef-SJC" in output
    assert "Turnstile console warning: code=600010" in output
    assert output.count("code=unknown") == 1
    assert "pageerror=1" in output
    assert "Turnstile console warning=2" in output
    assert "Turnstile console error=1" in output
    assert "Turnstile resource failed: net::ERR_TIMED_OUT" in output
    assert "hCaptcha resource failed: HTTP 503" in output
    assert "submit failed, elapsed=" in output
    assert "private" not in output


def test_challenge_success_ignores_unrelated_failures_and_invalid_ray(captcha_notify: Mock) -> None:
    messages: list[str] = []
    log = SimpleNamespace(debug=messages.append, warning=messages.append, success=messages.append)

    async def run() -> None:
        page = WplacePage(cast("Any", SimpleNamespace(log=log, progress=NO_PROGRESS)))
        response = SimpleNamespace(status=403, headers={"cf-ray": "private"})
        page._handle_paint_response(cast("Any", response), {"error": "challenge-required", "tier": 3})
        captcha_notify.assert_called_once()
        page._handle_paint_response(cast("Any", response), {"error": "challenge-required", "tier": 4})
        captcha_notify.assert_called_once()
        request = SimpleNamespace(url="https://hcaptcha.com.example.org/", failure="net::ERR_FAILED")
        page._on_request_failed(cast("Any", request))
        page._on_console_log(cast("Any", SimpleNamespace(text=f"{page._channel_id} submit-success 1")))
        page.ensure_submit_succeeded()
        assert not page.has_captcha
        assert page.challenge_finished.is_set()

    anyio.run(run)
    output = "\n".join(messages)
    assert "WPlace tier=3, HTTP 403, cf-ray=unknown" in output
    assert "submit succeeded, elapsed=" in output
    assert "resource failed" not in output
    assert "private" not in output


@pytest.mark.parametrize("result", ["submit-success 0", "submit-error failed"])
def test_late_challenge_body_does_not_notify_after_submit_result(result: str, captcha_notify: Mock) -> None:
    async def run() -> None:
        page = WplacePage(UserContext(cast("Any", SimpleNamespace(identifier="test-user"))))

        async def text() -> str:
            page._on_console_log(cast("Any", SimpleNamespace(text=f"{page._channel_id} {result}")))
            return '{"error":"challenge-required","tier":2}'

        response = SimpleNamespace(ok=False, status=403, headers={}, text=text)
        await page._read_paint_response(cast("Any", response))
        captcha_notify.assert_not_called()
        assert not page.has_captcha

    anyio.run(run)
