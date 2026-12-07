from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError

import app.schemas.wplace as wplace_schema
from app.schemas.wplace import WplaceUserInfo


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "charges": {"cooldownMs": 2_000, "count": 1.5, "max": 3},
        "droplets": 0,
        "extraColorsBitmap": 0,
        "flagsBitmap": "",
        "id": 123,
        "level": 2.5,
        "name": "Painter",
        "pixelsPainted": 12,
        "timeoutUntil": datetime(2026, 1, 1, tzinfo=UTC),
    }
    payload.update(overrides)
    return payload


def test_wplace_user_info_rejects_negative_account_numbers() -> None:
    invalid_fields = (
        "charges.cooldownMs",
        "charges.count",
        "charges.max",
        "droplets",
        "level",
        "pixelsPainted",
    )
    for field in invalid_fields:
        payload = _payload()
        if field.startswith("charges."):
            charges = payload["charges"]
            assert isinstance(charges, dict)
            charges[field.removeprefix("charges.")] = -1
        else:
            payload[field] = -1

        with pytest.raises(ValidationError):
            WplaceUserInfo.model_validate(payload)


@pytest.mark.parametrize("field", ["charges.count", "level"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_wplace_user_info_rejects_nonfinite_float_fields(field: str, value: float) -> None:
    payload = _payload()
    if field == "charges.count":
        charges = payload["charges"]
        assert isinstance(charges, dict)
        charges["count"] = value
    else:
        payload[field] = value

    with pytest.raises(ValidationError):
        WplaceUserInfo.model_validate(payload)


@pytest.mark.parametrize(
    "timeout_until",
    [datetime(2026, 1, 1, 12, tzinfo=UTC).replace(tzinfo=None), "2026-01-01T12:00:00"],
)
def test_wplace_user_info_rejects_naive_timeout(timeout_until: datetime | str) -> None:
    with pytest.raises(ValidationError):
        WplaceUserInfo.model_validate(_payload(timeoutUntil=timeout_until))


def test_wplace_user_info_accepts_zero_and_fractional_account_numbers() -> None:
    zero = WplaceUserInfo.model_validate(
        _payload(
            charges={"cooldownMs": 0, "count": 0, "max": 0},
            droplets=0,
            level=0,
            pixelsPainted=0,
        )
    )
    assert zero.charges.cooldown_ms == 0
    assert zero.charges.count == 0
    assert zero.charges.max == 0
    assert zero.droplets == 0
    assert zero.level == 0
    assert zero.pixels_painted == 0

    fractional = WplaceUserInfo.model_validate(_payload())
    assert fractional.charges.count == 1.5
    assert fractional.level == 2.5
    assert fractional.next_level_pixels() == 76
    assert fractional.charges.remaining_secs() == 3
    assert fractional.charges.secs_until(2.5) == pytest.approx(2)


def test_wplace_user_info_accepts_count_above_max() -> None:
    user_info = WplaceUserInfo.model_validate(_payload(charges={"cooldownMs": 1_000, "count": 2.5, "max": 2}))

    assert user_info.charges.count > user_info.charges.max
    assert user_info.charges.remaining_secs() == 0


def test_timed_out_uses_aware_offset_against_deterministic_utc_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)

    class FrozenClock:
        @staticmethod
        def now(tz: object | None = None) -> datetime:
            assert tz is UTC
            return now

    monkeypatch.setattr(wplace_schema, "datetime", FrozenClock)
    before_now = WplaceUserInfo.model_validate(
        _payload(timeoutUntil=datetime(2026, 1, 1, 14, tzinfo=timezone(timedelta(hours=3))))
    )
    after_now = WplaceUserInfo.model_validate(
        _payload(timeoutUntil=datetime(2026, 1, 1, 13, 30, tzinfo=timezone(timedelta(hours=1))))
    )

    assert not before_now.is_timed_out()
    assert after_now.is_timed_out()
    assert not WplaceUserInfo.model_validate(_payload(timeoutUntil=now)).is_timed_out()
