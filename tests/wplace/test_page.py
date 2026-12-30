from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import anyio
import loguru
import pytest

from app.const import APP_NAME_HUMAN_READABLE
from app.exception import PaintRequestFailed
from app.i18n import tr
from app.log import logger
from app.utils import toast
from app.wplace.page import UserContext, WplacePage


@pytest.fixture
def captcha_notify(monkeypatch: pytest.MonkeyPatch) -> Mock:
    notify = Mock()
    monkeypatch.setattr(toast, "notify", notify)
    return notify


def test_page_callback_keeps_page_owner_without_changing_dispatcher_context() -> None:
    messages: list[loguru.Message] = []

    async def exercise() -> None:
        context = UserContext(cast("Any", SimpleNamespace(identifier="page-owner")))
        page = WplacePage(context, "test")
        with logger.contextualize(user_id="dispatcher"):
            page._on_console_log(cast("Any", SimpleNamespace(text="test submit-success 1")))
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
        context = SimpleNamespace(log=SimpleNamespace(debug=messages.append, warning=messages.append))
        page = WplacePage(cast("Any", context), "test")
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
        page = WplacePage(cast("Any", SimpleNamespace(log=log)), "test")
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
        page._on_console_log(cast("Any", SimpleNamespace(text="test submit-error private")))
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
        page = WplacePage(cast("Any", SimpleNamespace(log=log)), "test")
        response = SimpleNamespace(status=403, headers={"cf-ray": "private"})
        page._handle_paint_response(cast("Any", response), {"error": "challenge-required", "tier": 3})
        captcha_notify.assert_called_once()
        page._handle_paint_response(cast("Any", response), {"error": "challenge-required", "tier": 4})
        captcha_notify.assert_called_once()
        request = SimpleNamespace(url="https://hcaptcha.com.example.org/", failure="net::ERR_FAILED")
        page._on_request_failed(cast("Any", request))
        page._on_console_log(cast("Any", SimpleNamespace(text="test submit-success 1")))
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
        page = WplacePage(UserContext(cast("Any", SimpleNamespace(identifier="test-user"))), "test")

        async def text() -> str:
            page._on_console_log(cast("Any", SimpleNamespace(text=f"test {result}")))
            return '{"error":"challenge-required","tier":2}'

        response = SimpleNamespace(ok=False, status=403, headers={}, text=text)
        await page._read_paint_response(cast("Any", response))
        captcha_notify.assert_not_called()
        assert not page.has_captcha

    anyio.run(run)
