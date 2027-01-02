from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import anyio
import pytest

import app.wplace.paint as paint_module
from app.exception import PaintFinished, RetryableError, TokenExpired
from app.schemas import WplacePixelCoords
from app.wplace.page import UserContext
from app.wplace.paint_input.common import Pixel
from app.wplace.progress import WaitReason


def test_paint_batch_keeps_first_target_and_pixel_order_across_tile_boundaries() -> None:
    base = WplacePixelCoords(602, 769, 999, 999)
    batch = paint_module._construct_paint_batch(base, [Pixel(1, 1, 7), Pixel(0, 1, 2), Pixel(0, 0, 7)])

    assert batch.location == WplacePixelCoords(603, 770, 0, 0)
    assert batch.paint_args == [
        ((603, 770), (0, 0), 7),
        ((602, 770), (999, 0), 2),
        ((602, 769), (999, 999), 7),
    ]


def test_busy_colors_wait_then_become_eligible_without_losing_area_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    area = object()
    template = SimpleNamespace(crop=lambda _: area)
    user = SimpleNamespace(
        identifier="waiting",
        credentials=SimpleNamespace(token=SimpleNamespace(get_secret_value=lambda: "test")),
        template=template,
        selected_area=(0, 0, 1, 1),
        preferred_colors=[],
        min_paint_charges=1,
        auto_purchase=None,
    )
    painter = paint_module.Painter(cast("Any", user))
    owner = paint_module.Painter(cast("Any", SimpleNamespace(identifier="owner")))
    info = cast(
        "Any", SimpleNamespace(own_colors={"Black", "White"}, charges=SimpleNamespace(count=5, secs_until=lambda _: 0))
    )
    black = SimpleNamespace(name="Black", count=3, is_paid=False)
    white = SimpleNamespace(name="White", count=0, is_paid=False)
    locked = SimpleNamespace(name="Gray", count=5, is_paid=True)

    async def diff(target: object, *, include_pixels: bool) -> list[SimpleNamespace]:
        assert include_pixels
        return [black] if target is area else [black, white, locked]

    monkeypatch.setattr(paint_module, "calc_template_diff", diff)
    monkeypatch.setattr(paint_module, "resolve_js", AsyncMock(return_value=None))
    monkeypatch.setattr(paint_module, "is_token_expired", lambda _: False)
    monkeypatch.setattr(painter, "get_user_info", AsyncMock(return_value=info))

    async def exercise() -> None:
        context = UserContext(painter.user)
        async with owner.claim_painting_color(["Black"]):
            result = await painter.run_cycle(context, first_cycle=True)
            assert isinstance(result, paint_module.Wait)
            assert result.wake_at > paint_module.time.monotonic()
            assert result.reason is WaitReason.BLOCKED
            white.count = 1
            assert await painter.select_paint_color(info, 5) == (template, [white])
        assert await painter.select_paint_color(info, 5) == (area, [black])
        black.count = white.count = 0
        assert await painter.run_cycle(context, first_cycle=True) == "finished"

    anyio.run(exercise)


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
