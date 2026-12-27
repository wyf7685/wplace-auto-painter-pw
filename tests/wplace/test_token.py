import base64
import datetime as dt
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Self

import pytest

import app.wplace.credentials as credentials

NOW = dt.datetime(2037, 1, 1, tzinfo=dt.UTC)
NOW_TS = int(NOW.timestamp())


def token_from_payload_bytes(payload: bytes) -> str:
    encoded_payload = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    return f"header.{encoded_payload}.signature"


def _payload_bytes(exp: int | str, iat: int | str = 0) -> bytes:
    payload = {"userId": 1, "sessionId": "session", "iss": "issuer", "exp": exp, "iat": iat}
    return json.dumps(payload).encode()


def token_for_timestamps(exp: int | str, iat: int | str = 0) -> str:
    return token_from_payload_bytes(_payload_bytes(exp, iat))


@pytest.fixture
def freeze_utc_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[dt.datetime], None]:
    def freeze(now: dt.datetime) -> None:
        assert now.tzinfo is dt.UTC

        class FrozenDateTime(dt.datetime):
            @classmethod
            def now(cls, tz: dt.tzinfo | None = None) -> Self:
                assert tz is dt.UTC
                return cls.fromtimestamp(now.timestamp(), tz)

        monkeypatch.setattr(credentials, "dt", SimpleNamespace(datetime=FrozenDateTime, UTC=dt.UTC))

    return freeze


@pytest.mark.parametrize(
    ("seconds_from_now", "ahead_secs", "expected"),
    [
        (-1, 0, True),
        (1, 0, False),
        (59, 60, True),
        (60, 60, False),
    ],
)
def test_expiration_and_ahead_threshold(
    freeze_utc_clock: Callable[[dt.datetime], None], seconds_from_now: int, ahead_secs: int, expected: bool
) -> None:
    freeze_utc_clock(NOW)

    assert credentials.is_token_expired(token_for_timestamps(NOW_TS + seconds_from_now), ahead_secs) is expected


@pytest.mark.parametrize("claim", ["exp", "iat"])
@pytest.mark.parametrize("timestamp", [10**100, -(10**100)])
def test_unrepresentable_timestamps_fail_validation_and_expire(
    freeze_utc_clock: Callable[[dt.datetime], None], claim: str, timestamp: int
) -> None:
    freeze_utc_clock(NOW)
    exp = timestamp if claim == "exp" else NOW_TS + 3600
    iat = timestamp if claim == "iat" else 0
    assert credentials.is_token_expired(token_for_timestamps(exp, iat)) is True


@pytest.mark.parametrize(
    "expected",
    [dt.datetime(2038, 1, 19, 3, 14, 8, tzinfo=dt.UTC), dt.datetime(3000, 1, 1, tzinfo=dt.UTC)],
)
def test_post_2038_timestamp_remains_unix_seconds(
    freeze_utc_clock: Callable[[dt.datetime], None], expected: dt.datetime
) -> None:
    freeze_utc_clock(NOW)
    payload = _payload_bytes(int(expected.timestamp()))
    assert credentials.TokenPayload.model_validate_json(payload).expires_at == expected
    assert credentials.is_token_expired(token_from_payload_bytes(payload), ahead_secs=0) is False


def test_integer_string_timestamps_keep_normal_parsing(freeze_utc_clock: Callable[[dt.datetime], None]) -> None:
    freeze_utc_clock(NOW)
    assert credentials.is_token_expired(token_for_timestamps(str(NOW_TS + 60), "0")) is False


@pytest.mark.parametrize("structure", ["", "header.{payload}", "header.{payload}.signature.extra"])
def test_malformed_token_structure_is_expired(freeze_utc_clock: Callable[[dt.datetime], None], structure: str) -> None:
    freeze_utc_clock(NOW)
    payload = token_for_timestamps(NOW_TS + 3600).split(".")[1]
    assert credentials.is_token_expired(structure.format(payload=payload)) is True


@pytest.mark.parametrize("payload", [b"not-json", b"\xff", b"{}"])
def test_malformed_payload_is_expired(payload: bytes) -> None:
    assert credentials.is_token_expired(token_from_payload_bytes(payload)) is True
