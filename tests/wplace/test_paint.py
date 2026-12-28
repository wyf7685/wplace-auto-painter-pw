from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest

import app.wplace.paint as paint_module
from app.exception import PaintFinished, RetryableError, TokenExpired
from app.schemas import WplacePixelCoords
from app.wplace.page import UserContext
from app.wplace.paint_input.common import Pixel


def test_paint_batch_keeps_first_target_and_pixel_order_across_tile_boundaries() -> None:
    base = WplacePixelCoords(602, 769, 999, 999)
    batch = paint_module._construct_paint_batch(base, [Pixel(1, 1, 7), Pixel(0, 1, 2), Pixel(0, 0, 7)])

    assert batch.location == WplacePixelCoords(603, 770, 0, 0)
    assert batch.paint_args == [
        ((603, 770), (0, 0), 7),
        ((602, 770), (999, 0), 2),
        ((602, 769), (999, 999), 7),
    ]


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
