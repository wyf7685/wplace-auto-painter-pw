import threading
from typing import Any, Self

import pytest

from app.update.errors import UpdateError, UpdateErrorCode
from app.update.model import (
    UPDATE_DATA_NAME,
    DigestSpec,
    UpdateDataSpec,
)
from scripts.release import github, history


def test_range_wait_ends_at_history_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = UpdateDataSpec(
        name=UPDATE_DATA_NAME, format=1, size=8, sha256="a" * 64, index=DigestSpec(size=4, sha256="b" * 64)
    )
    unblock = threading.Event()
    finished = threading.Event()
    timeouts: list[float] = []

    def stalled(*_args: object, timeout: float) -> bytes:
        timeouts.append(timeout)
        unblock.wait(2)
        finished.set()
        return b"data"

    ticks = iter([9.0, 10.0])
    monkeypatch.setattr(history.time, "monotonic", lambda: next(ticks, 10.0))
    monkeypatch.setattr(github, "fetch_index_range", stalled)
    try:
        with history.deadline.set(10.0), pytest.raises(TimeoutError):
            history._read_index("https://github.com/owner/repo", spec)
    finally:
        unblock.set()
    assert finished.wait(2)
    assert timeouts == [1.0]


def test_fetch_index_range_validates_content_range(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    class Response:
        status = 206

        def __init__(self) -> None:
            self.headers = {"Content-Range": "bytes 0-3/10"}

        def read(self, size: int) -> bytes:
            seen["read"] = size
            return b"data"

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class Opener:
        def open(self, request: Any, timeout: int) -> Response:
            seen["range"] = request.get_header("Range")
            seen["timeout"] = timeout
            return Response()

    monkeypatch.setattr(github.urllib.request, "build_opener", lambda *_args: Opener())
    assert (
        github.fetch_index_range("https://github.com/owner/repo/releases/download/v1/update-data.bin", 0, 4, 10)
        == b"data"
    )
    assert seen == {"read": 5, "range": "bytes=0-3", "timeout": github.RANGE_TIMEOUT_SECONDS}


@pytest.mark.parametrize(
    ("status", "content_range", "read_length"),
    [
        (206, "bytes 0-3/11", 4),
        (206, None, 4),
        (200, None, 4),
        (206, "bytes 0-3/10", 2),
        (206, "bytes 0-3/10", 5),
    ],
)
def test_fetch_index_range_rejects_invalid_responses(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    content_range: str | None,
    read_length: int,
) -> None:
    class Response:
        headers = {"Content-Range": content_range} if content_range else {}

        def __init__(self) -> None:
            self.status = status

        def read(self, _size: int) -> bytes:
            return b"x" * read_length

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class Opener:
        def open(self, _request: object, timeout: int) -> Response:
            del timeout
            return Response()

    monkeypatch.setattr(github.urllib.request, "build_opener", lambda *_args: Opener())
    with pytest.raises(RuntimeError):
        github.fetch_index_range("https://github.com/owner/repo/releases/download/v1/update-data.bin", 0, 4, 10)


def test_trusted_redirect_handler_rejects_untrusted_host() -> None:
    handler = github._TrustedRedirectHandler()
    untrusted_url = "https://untrusted.test/signed?token=secret"
    with pytest.raises(UpdateError) as error:
        handler.redirect_request(None, None, 302, "Found", {}, untrusted_url)
    assert error.value.code is UpdateErrorCode.INVALID_URL
    assert error.value.context == {}
    assert untrusted_url not in str(error.value)


def test_fetch_index_range_rejects_untrusted_host_without_logging_url(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("untrusted URL must not be opened")

    monkeypatch.setattr(github.urllib.request, "build_opener", fail)
    untrusted_url = "https://untrusted.test/signed?token=secret-token"
    with pytest.raises(UpdateError) as error:
        github.fetch_index_range(untrusted_url, 0, 4, 10)
    assert error.value.code is UpdateErrorCode.INVALID_URL
    assert error.value.context == {}
    assert untrusted_url not in str(error.value)
    assert "secret-token" not in str(error.value)


def test_update_data_download_url_rejects_untrusted_asset_url(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = UpdateDataSpec(
        name=UPDATE_DATA_NAME,
        format=1,
        size=200,
        sha256="d" * 64,
        index=DigestSpec(size=100, sha256="e" * 64),
    )
    untrusted_url = "https://untrusted.test/signed?token=secret-token"
    monkeypatch.setattr(
        github,
        "_read_release_rest",
        lambda _tag, **_kwargs: {
            "tag_name": "v0.3.4",
            "draft": False,
            "prerelease": False,
            "assets": [
                {
                    "name": UPDATE_DATA_NAME,
                    "state": "uploaded",
                    "size": spec.size,
                    "digest": f"sha256:{spec.sha256}",
                    "browser_download_url": untrusted_url,
                }
            ],
        },
    )
    with pytest.raises(UpdateError) as error:
        github.update_data_download_url("v0.3.4", spec)
    assert error.value.code is UpdateErrorCode.INVALID_URL
    assert error.value.context == {}
    assert untrusted_url not in str(error.value)
    assert "secret-token" not in str(error.value)
