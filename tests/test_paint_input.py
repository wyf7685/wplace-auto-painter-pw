import asyncio
import math
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from itertools import pairwise
from types import SimpleNamespace
from typing import Any, cast

import anyio
import httpx2
import pytest

import app.wplace.paint as paint_module
from app.exception import (
    PaintFinished,
    PaintRequestFailed,
    ResolveFailed,
    ResolveTemporarilyUnavailable,
    RetryableError,
    TokenExpired,
)
from app.wplace.page import WplacePage
from app.wplace.paint_input.common import Pixel
from app.wplace.paint_input.space_drag_retrace import plan_space_drag_strokes
lazy from app.wplace.page import page as page_module


def _bresenham(start: tuple[int, int], end: tuple[int, int]) -> set[tuple[int, int]]:
    x, y = start
    target_x, target_y = end
    dx = abs(target_x - x)
    dy = abs(target_y - y)
    step_x = 1 if x < target_x else -1
    step_y = 1 if y < target_y else -1
    error = dx - dy
    points: set[tuple[int, int]] = set()

    while True:
        points.add((x, y))
        if (x, y) == (target_x, target_y):
            return points
        twice_error = 2 * error
        if twice_error > -dy:
            error -= dy
            x += step_x
        if twice_error < dx:
            error += dx
            y += step_y


def _expanded_stroke(stroke: list[Pixel]) -> set[tuple[int, int]]:
    points = {(stroke[0].x, stroke[0].y)}
    for previous, current in pairwise(stroke):
        points.update(_bresenham((previous.x, previous.y), (current.x, current.y)))
    return points


def test_space_drag_strokes_do_not_bridge_untargeted_pixels() -> None:
    pixels = [
        Pixel(0, 0, 1),
        Pixel(0, 1, 1),
        Pixel(4, 0, 1),
        Pixel(4, 1, 1),
        Pixel(5, 1, 2),
    ]

    strokes = plan_space_drag_strokes(pixels)

    assert strokes == [pixels[:2], pixels[2:4], pixels[4:]]
    targets = {(pixel.x, pixel.y) for pixel in pixels}
    assert set().union(*(_expanded_stroke(stroke) for stroke in strokes)) == targets


def test_space_drag_strokes_stay_within_anchor_radius() -> None:
    pixels = [Pixel(x, 0, 1) for x in range(5)]

    assert plan_space_drag_strokes(pixels, max_radius=2) == [pixels[:3], pixels[3:]]


def test_setup_paint_distinguishes_completion_from_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    user = cast("Any", SimpleNamespace(identifier="test-user"))
    monkeypatch.setattr(
        paint_module.Config,
        "load",
        staticmethod(lambda: SimpleNamespace(users=[user])),
    )

    async def run_with(error: Exception) -> bool:
        async def stop_painter(_self: paint_module.Painter) -> float:
            raise error

        monkeypatch.setattr(paint_module.Painter, "_run_once", stop_painter)
        return await paint_module.setup_paint()

    assert asyncio.run(run_with(PaintFinished("complete")))
    assert not asyncio.run(run_with(TokenExpired("expired")))
    assert not asyncio.run(run_with(ResolveFailed("unsupported JS modules")))


def test_setup_paint_reports_failure_without_stopping_other_users(monkeypatch: pytest.MonkeyPatch) -> None:
    failed_user = cast("Any", SimpleNamespace(identifier="failed-user"))
    healthy_user = cast("Any", SimpleNamespace(identifier="healthy-user"))
    monkeypatch.setattr(
        paint_module.Config,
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

        class PainterStub:
            def __init__(self, user: Any) -> None:
                self.user = user

            async def run(self) -> None:
                if self.user.identifier == "failed-user":
                    raise TokenExpired("expired")
                healthy_started.set()
                await keep_healthy_running.wait()

        monkeypatch.setattr(paint_module, "Painter", PainterStub)

        def report_failure(identifier: str) -> None:
            reported_users.append(identifier)
            failure_reported.set()

        async def run_setup() -> None:
            setup_results.append(await paint_module.setup_paint(report_failure))

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(run_setup)
            await failure_reported.wait()
            await healthy_started.wait()

            assert reported_users == ["failed-user"]
            assert setup_results == []
            task_group.cancel_scope.cancel()

    anyio.run(exercise)


@pytest.mark.parametrize(
    ("deadlines", "mixed_error", "expected_wait"),
    [((220,), False, 120), ((160, 220), False, 120), ((99,), False, 1), ((220,), True, 120)],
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

    async def run_once() -> float:
        raise ExceptionGroup("recoverable failures", [ExceptionGroup("nested failures", errors)])

    monkeypatch.setattr(painter, "_run_once", run_once)
    monkeypatch.setattr(paint_module, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(paint_module.random, "uniform", lambda _low, _high: 1.0)

    assert anyio.run(painter._run_once_with_catch) == expected_wait


@pytest.mark.parametrize(
    ("other_error", "propagates"),
    [
        (RetryableError("temporary failure", retry_at=220), False),
        (PaintRequestFailed("paint failure"), False),
        (httpx2.RequestError("network failure"), False),
        (RuntimeError("unexpected failure"), False),
        (
            ExceptionGroup(
                "mixed failures", [RetryableError("temporary failure", retry_at=220), RuntimeError("error")]
            ),
            False,
        ),
        (ResolveFailed("unsupported JS modules"), True),
        (TokenExpired("expired token"), True),
    ],
)
def test_painter_preserves_completion_in_exception_groups(
    monkeypatch: pytest.MonkeyPatch, other_error: Exception, propagates: bool
) -> None:
    painter = paint_module.Painter(cast("Any", SimpleNamespace(identifier="test-user")))

    async def run_once() -> float:
        raise ExceptionGroup(
            "concurrent failures", [ExceptionGroup("finished", [PaintFinished("complete")]), other_error]
        )

    monkeypatch.setattr(painter, "_run_once", run_once)
    monkeypatch.setattr(paint_module, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(paint_module.random, "uniform", lambda _low, _high: 1.0)

    if propagates:
        with pytest.raises(ExceptionGroup) as exc_info:
            anyio.run(painter._run_once_with_catch)
        assert exc_info.value.subgroup(type(other_error)) is not None
    else:
        assert anyio.run(painter._run_once_with_catch) is None


def test_setup_paint_retries_shared_resolver_block_without_failing_users(monkeypatch: pytest.MonkeyPatch) -> None:
    users = [SimpleNamespace(identifier="first-user"), SimpleNamespace(identifier="second-user")]
    attempts: dict[str, int] = {}
    active_contexts: set[str] = set()
    waits: list[float] = []
    failed_users: list[str] = []
    monkeypatch.setattr(paint_module.Config, "load", lambda: SimpleNamespace(users=users))
    monkeypatch.setattr(paint_module, "time", SimpleNamespace(monotonic=lambda: 100.0))

    @asynccontextmanager
    async def context(user: Any) -> AsyncGenerator[Any]:
        active_contexts.add(user.identifier)
        try:
            yield SimpleNamespace()
        finally:
            active_contexts.remove(user.identifier)

    async def run_once(painter: paint_module.Painter) -> float:
        identifier = painter.user.identifier
        attempts[identifier] = attempts.get(identifier, 0) + 1
        if attempts[identifier] == 1:
            raise ResolveTemporarilyUnavailable("chunks/limited.js", status=429, retry_at=220)
        raise PaintFinished("complete")

    async def sleep(delay: float) -> None:
        if delay != 30:
            assert not active_contexts
            waits.append(delay)
        await anyio.lowlevel.checkpoint()

    monkeypatch.setattr(paint_module.UserContext, "create", context)
    monkeypatch.setattr(paint_module.Painter, "_run_once", run_once)
    monkeypatch.setattr(paint_module.anyio, "sleep", sleep)

    async def run() -> None:
        with anyio.fail_after(5):
            assert await paint_module.setup_paint(failed_users.append)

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

    assert events[0] == ("mouse_up", "left")
    assert events[1][0:3] == ("mouse_move", 640.0, 360.0)
    assert events[2] == ("key_down", "Space")
    assert events[3][0:3] == ("mouse_move", 648.192, 360.0)
    assert events[4] == ("key_up", "Space")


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
