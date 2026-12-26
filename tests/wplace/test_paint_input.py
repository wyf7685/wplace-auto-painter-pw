import asyncio
import math
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from itertools import pairwise
from types import SimpleNamespace
from typing import Any, cast

import anyio
import loguru
import pytest

import app.wplace.paint as paint_module
import app.wplace.runner as runner_module
import app.wplace.session as session_module
from app.exception import PaintFinished, PaintRequestFailed, ResolveTemporarilyUnavailable, RetryableError, TokenExpired
from app.log import logger
from app.wplace.page import UserContext, WplacePage
from app.wplace.paint_input.common import Pixel
from app.wplace.paint_input.space_drag_retrace import plan_space_drag_strokes
lazy from app.wplace.page import page as page_module


def test_space_drag_strokes_do_not_bridge_untargeted_pixels() -> None:
    pixels = [
        Pixel(0, 0, 1),
        Pixel(0, 1, 1),
        Pixel(4, 0, 1),
        Pixel(4, 1, 1),
        Pixel(5, 1, 2),
    ]

    strokes = plan_space_drag_strokes(pixels)

    assert {(pixel.x, pixel.y, pixel.color) for stroke in strokes for pixel in stroke} == {
        (pixel.x, pixel.y, pixel.color) for pixel in pixels
    }
    for stroke in strokes:
        assert len({pixel.color for pixel in stroke}) == 1
        assert all(max(abs(a.x - b.x), abs(a.y - b.y)) <= 1 for a, b in pairwise(stroke))


def test_space_drag_strokes_stay_within_anchor_radius() -> None:
    pixels = [Pixel(x, x, 1) for x in range(6)]

    strokes = plan_space_drag_strokes(pixels, max_radius=2)

    assert {(p.x, p.y) for stroke in strokes for p in stroke} == {(p.x, p.y) for p in pixels}
    assert max(max(abs(p.x - stroke[0].x), abs(p.y - stroke[0].y)) for stroke in strokes for p in stroke) == 2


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


@pytest.mark.parametrize(
    ("deadlines", "mixed_error", "expected_wait"),
    [((160, 220), False, 120), ((99,), False, 1), ((220,), True, 120)],
)
def test_painter_preserves_retry_deadline_in_exception_groups(
    monkeypatch: pytest.MonkeyPatch, deadlines: tuple[float, ...], mixed_error: bool, expected_wait: float
) -> None:
    painter = paint_module.Painter(cast("Any", SimpleNamespace(identifier="test-user")))
    errors: list[Exception] = [
        RetryableError("temporary dependency failure", retry_at=deadline) for deadline in deadlines
    ]
    if mixed_error:
        errors.append(RuntimeError("another concurrent failure"))

    async def run_once(_context: UserContext, _limit: float) -> None:
        raise ExceptionGroup("recoverable failures", [ExceptionGroup("nested failures", errors)])

    monkeypatch.setattr(painter, "_run_once", run_once)
    monkeypatch.setattr(paint_module, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(paint_module.random, "uniform", lambda _low, _high: 1.0)

    result = anyio.run(lambda: painter.run_cycle(UserContext(painter.user), first_cycle=True))
    assert result == paint_module.Retry(retry_at=100 + expected_wait)


@pytest.mark.parametrize(
    ("other_error", "propagates"),
    [
        (RetryableError("temporary failure", retry_at=220), False),
        (
            ExceptionGroup(
                "mixed failures", [RetryableError("temporary failure", retry_at=220), RuntimeError("error")]
            ),
            False,
        ),
        (TokenExpired("expired token"), True),
    ],
)
def test_painter_preserves_completion_in_exception_groups(
    monkeypatch: pytest.MonkeyPatch, other_error: Exception, propagates: bool
) -> None:
    painter = paint_module.Painter(cast("Any", SimpleNamespace(identifier="test-user")))

    async def run_once(_context: UserContext, _limit: float) -> None:
        raise ExceptionGroup(
            "concurrent failures", [ExceptionGroup("finished", [PaintFinished("complete")]), other_error]
        )

    monkeypatch.setattr(painter, "_run_once", run_once)
    monkeypatch.setattr(paint_module, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(paint_module.random, "uniform", lambda _low, _high: 1.0)

    if propagates:
        with pytest.raises(ExceptionGroup) as exc_info:
            anyio.run(lambda: painter.run_cycle(UserContext(painter.user), first_cycle=True))
        assert exc_info.value.subgroup(type(other_error)) is not None
    else:
        assert anyio.run(lambda: painter.run_cycle(UserContext(painter.user), first_cycle=True)) == "finished"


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


class FakeMouse:
    def __init__(self, events: list[tuple[object, ...]], fail_on_move: int | None = None) -> None:
        self.events = events
        self.fail_on_move = fail_on_move
        self.move_count = 0

    async def up(self, *, button: str) -> None:
        self.events.append(("mouse_up", button))

    async def down(self, *, button: str) -> None:
        self.events.append(("mouse_down", button))

    async def move(self, x: float, y: float, *, steps: int = 1) -> None:
        self.move_count += 1
        self.events.append(("mouse_move", x, y, steps))
        if self.move_count == self.fail_on_move:
            raise RuntimeError("mouse move failed")


class FakeKeyboard:
    def __init__(self, events: list[tuple[object, ...]]) -> None:
        self.events = events

    async def down(self, key: str) -> None:
        self.events.append(("key_down", key))

    async def up(self, key: str) -> None:
        self.events.append(("key_up", key))


class BlockingKeyboard(FakeKeyboard):
    def __init__(self, events: list[tuple[object, ...]], down_started: asyncio.Event) -> None:
        super().__init__(events)
        self.down_started = down_started

    async def down(self, key: str) -> None:
        await super().down(key)
        self.down_started.set()
        await asyncio.Event().wait()


class FakeBrowserPage:
    def __init__(
        self,
        events: list[tuple[object, ...]],
        fail_on_move: int | None = None,
        keyboard: FakeKeyboard | None = None,
    ) -> None:
        self.viewport_size = {"width": 1280, "height": 720}
        self.mouse = FakeMouse(events, fail_on_move)
        self.keyboard = keyboard or FakeKeyboard(events)


def _wplace_page(
    events: list[tuple[object, ...]],
    fail_on_move: int | None = None,
    keyboard: FakeKeyboard | None = None,
) -> WplacePage:
    page = object.__new__(WplacePage)
    page.page = cast("Any", FakeBrowserPage(events, fail_on_move, keyboard))
    return page


class InertialMouse(FakeMouse):
    """Model MapLibre's rendered pan sampling without browser or network state."""

    def __init__(self, events: list[tuple[object, ...]], render_delay: float) -> None:
        super().__init__(events)
        self.render_delay = render_delay
        self.time = 0.0
        self.position = (0.0, 0.0)
        self.pressed = False
        self.displacement = [0.0, 0.0]
        self.pending: list[tuple[float, float, float]] = []
        self.samples: list[tuple[float, float, float]] = []

    async def sleep(self, delay: float) -> None:
        self.time += delay
        while self.pending and self.pending[0][0] <= self.time:
            sample = self.pending.pop(0)
            self.displacement[0] += sample[1]
            self.displacement[1] += sample[2]
            self.samples.append(sample)

    async def render(self, _expression: str) -> None:
        await self.sleep(self.render_delay + 1 / 60)

    async def move(self, x: float, y: float, *, steps: int = 1) -> None:
        await super().move(x, y, steps=steps)
        await self.sleep(1 / 60)
        dx, dy = x - self.position[0], y - self.position[1]
        if self.pressed and (dx or dy):
            self.pending.append((self.time + self.render_delay, dx, dy))
        self.position = (x, y)

    async def down(self, *, button: str) -> None:
        await super().down(button=button)
        self.pressed = True
        self.samples.clear()

    async def up(self, *, button: str) -> None:
        await super().up(button=button)
        if not self.pressed:
            return
        # A release renders any remaining input before computing pan inertia.
        await self.sleep(max(0.0, self.pending[-1][0] - self.time) if self.pending else 0.0)
        samples = [sample for sample in self.samples if self.time - sample[0] <= 0.160]
        if len(samples) >= 2:
            dx = sum(sample[1] for sample in samples)
            dy = sum(sample[2] for sample in samples)
            distance = math.hypot(dx, dy)
            if distance:
                duration = samples[-1][0] - samples[0][0]
                speed = min(distance * 0.3 / duration, 1400)
                amount = speed * speed / (2 * 2500 * 0.3)
                self.displacement[0] += dx * amount / distance
                self.displacement[1] += dy * amount / distance
        self.pressed = False


@pytest.mark.parametrize("offset", [(1, 0), (0, -1), (67, -43)])
@pytest.mark.parametrize("render_delay", [0.0, 0.12])
@pytest.mark.parametrize("upper_bound", [False, True])
@pytest.mark.parametrize("overshoot", [False, True])
def test_map_drag_preserves_requested_displacement(
    monkeypatch: pytest.MonkeyPatch,
    offset: tuple[int, int],
    render_delay: float,
    upper_bound: bool,
    overshoot: bool,
) -> None:
    events: list[tuple[object, ...]] = []
    mouse = InertialMouse(events, render_delay)
    page = _wplace_page(events)
    page.page = cast(
        "Any",
        SimpleNamespace(mouse=mouse, evaluate=mouse.render, viewport_size={"width": 1280, "height": 720}),
    )
    monkeypatch.setattr(page_module.anyio, "sleep", mouse.sleep)
    monkeypatch.setattr(page_module.random, "uniform", lambda low, high: high if upper_bound else low)
    monkeypatch.setattr(page_module.random, "randint", lambda low, _high: low)
    monkeypatch.setattr(page_module.random, "random", lambda: 0.0 if overshoot else 1.0)

    asyncio.run(page.move_by_pixel(*offset))

    assert mouse.displacement == pytest.approx([-offset[0] * 8.192, -offset[1] * 8.192])


def test_map_drag_releases_button_after_movement_failure() -> None:
    events: list[tuple[object, ...]] = []

    with pytest.raises(RuntimeError, match="mouse move failed"):
        asyncio.run(_wplace_page(events, fail_on_move=2)._move_by_pixel(1, 0))

    assert events[-1] == ("mouse_up", "left")


def test_map_drag_releases_button_when_cancelled_during_render(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[object, ...]] = []
    page = _wplace_page(events)

    async def run() -> None:
        render_started = anyio.Event()

        async def block_render(_expression: str) -> None:
            render_started.set()
            await anyio.sleep_forever()

        async def release_button(*, button: str) -> None:
            await anyio.lowlevel.checkpoint()
            events.append(("mouse_up", button))

        monkeypatch.setattr(page.page, "evaluate", block_render, raising=False)
        monkeypatch.setattr(page.page.mouse, "up", release_button)
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(page._move_by_pixel, 1, 0)
            await render_started.wait()
            task_group.cancel_scope.cancel()

    anyio.run(run)

    assert events[-1] == ("mouse_up", "left")


def test_space_drag_uses_key_hold_around_mouse_movement() -> None:
    events: list[tuple[object, ...]] = []

    asyncio.run(_wplace_page(events).paint_space_drag([(0, 0), (1, 0)]))

    actions = [event[:3] for event in events]
    start = actions.index(("mouse_move", 640.0, 360.0))
    down = actions.index(("key_down", "Space"))
    end = actions.index(("mouse_move", 648.192, 360.0))
    up = actions.index(("key_up", "Space"))
    assert actions.index(("mouse_up", "left")) < start < down < end < up


def test_space_drag_releases_space_after_movement_failure() -> None:
    events: list[tuple[object, ...]] = []

    with pytest.raises(RuntimeError, match="mouse move failed"):
        asyncio.run(_wplace_page(events, fail_on_move=2).paint_space_drag([(0, 0), (1, 0)]))

    assert events[-1] == ("key_up", "Space")


def test_space_drag_releases_space_when_cancelled_during_key_down() -> None:
    events: list[tuple[object, ...]] = []

    async def run() -> None:
        down_started = asyncio.Event()
        keyboard = BlockingKeyboard(events, down_started)
        page = _wplace_page(events, keyboard=keyboard)
        task = asyncio.create_task(page.paint_space_drag([(0, 0)]))

        await down_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())

    assert events[-1] == ("key_up", "Space")


def test_response_classification_uses_full_body_without_logging_it() -> None:
    messages: list[str] = []

    async def text() -> str:
        return "private content" + " " * 400 + "<html>"

    async def run() -> None:
        context = SimpleNamespace(log=SimpleNamespace(debug=messages.append, warning=messages.append))
        page = WplacePage(cast("Any", context), "test")
        response = SimpleNamespace(ok=False, status=403, headers={}, text=text)
        await page._read_paint_response(cast("Any", response))
        assert page.has_captcha
        assert all("private content" not in message for message in messages)

    anyio.run(run)


def test_challenge_failure_logs_only_safe_browser_diagnostics() -> None:
    messages: list[str] = []
    log = SimpleNamespace(debug=messages.append, warning=messages.append, error=messages.append)

    async def run() -> None:
        page = WplacePage(cast("Any", SimpleNamespace(log=log)), "test")
        headers = {"cf-mitigated": "challenge", "cf-ray": "0123456789abcdef-SJC"}
        page._handle_paint_response(cast("Any", SimpleNamespace(status=403, headers=headers)), {})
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


def test_challenge_success_ignores_unrelated_failures_and_invalid_ray() -> None:
    messages: list[str] = []
    log = SimpleNamespace(debug=messages.append, warning=messages.append, success=messages.append)

    async def run() -> None:
        page = WplacePage(cast("Any", SimpleNamespace(log=log)), "test")
        response = SimpleNamespace(status=403, headers={"cf-ray": "private"})
        page._handle_paint_response(cast("Any", response), {"error": "challenge-required", "tier": 3})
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
