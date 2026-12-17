import json
import re
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import httpx2
import pytest

from app.exception import ResolveFailed, ResolveTemporarilyUnavailable
from app.log import logger
from app.utils import flatten_exception_group
from app.wplace.resolver import backoff, cache, download
from app.wplace.resolver.download import ChunkDownloader
from app.wplace.resolver.parse import find_patch_version


@pytest.mark.parametrize("healthy_duration", [0.0, 0.5, 2.0])
def test_download_worker_runs_ready_chunks_before_waiting_for_retries(
    monkeypatch: pytest.MonkeyPatch,
    healthy_duration: float,
    retry_delays: list[float],
    resolver_clock: SimpleNamespace,
) -> None:
    downloader = ChunkDownloader(Path("unused"), Path("unused"), max_workers=1)
    calls: list[tuple[str, float]] = []
    completed: list[str] = []
    attempts = 0

    async def download(chunk_name: str) -> None:
        nonlocal attempts
        calls.append((chunk_name, resolver_clock.now))
        if chunk_name == "chunks/retry.js":
            attempts += 1
            if attempts <= 3:
                raise OSError("temporary download failure")
        else:
            resolver_clock.now += healthy_duration
        completed.append(chunk_name)

    monkeypatch.setattr(downloader, "download_chunk", download)
    queue = [(0.0, "chunks/retry.js", 0), (1.0, "chunks/healthy.js", 0)]
    anyio.run(downloader.download_worker, queue)

    assert calls[:2] == [("chunks/retry.js", 100.0), ("chunks/healthy.js", 100.0)]
    assert calls[2:] == [("chunks/retry.js", 100.0 + max(1.0, healthy_duration) + index) for index in range(3)]
    assert completed == ["chunks/healthy.js", "chunks/retry.js"]
    expected_delays = [1.0, 1.0]
    if healthy_duration < 1:
        expected_delays.insert(0, 1.0 - healthy_duration)
    assert retry_delays == expected_delays


def test_download_worker_raises_last_error_after_retry_limit(
    monkeypatch: pytest.MonkeyPatch, retry_delays: list[float]
) -> None:
    downloader = ChunkDownloader(Path("unused"), Path("unused"), max_workers=1)
    errors = [OSError(f"attempt {index}") for index in range(4)]
    attempts = 0
    completed: list[str] = []

    async def download(chunk_name: str) -> None:
        nonlocal attempts
        if chunk_name == "chunks/broken.js":
            error = errors[attempts]
            attempts += 1
            raise error
        completed.append(chunk_name)

    monkeypatch.setattr(downloader, "download_chunk", download)
    queue = [(0.0, "chunks/broken.js", 0), (1.0, "chunks/healthy.js", 0)]
    with pytest.raises(OSError, match="attempt 3") as exc_info:
        anyio.run(downloader.download_worker, queue)

    assert exc_info.value is errors[-1]
    assert attempts == 4
    assert completed == ["chunks/healthy.js"]
    assert retry_delays == [1, 1, 1]


def test_prepare_chunks_retries_after_other_workers_exit(
    monkeypatch: pytest.MonkeyPatch, isolated_downloader: ChunkDownloader, retry_delays: list[float]
) -> None:
    downloader = isolated_downloader
    downloader.max_workers = 2
    attempts = {"chunks/retry.js": 0, "chunks/healthy.js": 0}
    completed: set[str] = set()

    async def run() -> None:
        healthy_finished = anyio.Event()
        retry_started = anyio.Event()

        async def download(chunk_name: str) -> None:
            attempts[chunk_name] += 1
            if chunk_name == "chunks/retry.js" and attempts[chunk_name] == 1:
                retry_started.set()
                await healthy_finished.wait()
                raise OSError("temporary download failure")
            if chunk_name == "chunks/healthy.js":
                await retry_started.wait()
            completed.add(chunk_name)
            if chunk_name == "chunks/healthy.js":
                healthy_finished.set()

        monkeypatch.setattr(downloader, "download_chunk", download)
        with anyio.fail_after(5):
            await downloader.prepare_chunks(set(attempts))

    anyio.run(run)

    assert attempts == {"chunks/retry.js": 2, "chunks/healthy.js": 1}
    assert completed == set(attempts)
    assert retry_delays == [1]


@pytest.mark.parametrize("cancel_during_retry", [False, True])
def test_download_worker_does_not_retry_cancellation(
    monkeypatch: pytest.MonkeyPatch, resolver_clock: SimpleNamespace, cancel_during_retry: bool
) -> None:
    downloader = ChunkDownloader(Path("unused"), Path("unused"), max_workers=1)
    calls: list[str] = []
    queue = [(0.0, "chunks/cancel.js", 0), (200.0, "chunks/healthy.js", 0)]

    async def run() -> None:
        with anyio.CancelScope() as scope:

            async def download(chunk_name: str) -> None:
                calls.append(chunk_name)
                if cancel_during_retry:
                    raise OSError("temporary download failure")
                scope.cancel()
                await anyio.lowlevel.checkpoint()

            monkeypatch.setattr(downloader, "download_chunk", download)

            async def cancel_retry(_delay: float) -> None:
                scope.cancel()
                await anyio.lowlevel.checkpoint()

            monkeypatch.setattr(anyio, "sleep", cancel_retry)
            await downloader.download_worker(queue)

        assert scope.cancelled_caught

    anyio.run(run)

    assert calls == ["chunks/cancel.js"]

    async def resume(chunk_name: str) -> None:
        calls.append(chunk_name)

    resolver_clock.now = 200.0
    monkeypatch.setattr(downloader, "download_chunk", resume)
    anyio.run(downloader.download_worker, queue)
    assert calls == ["chunks/cancel.js", "chunks/healthy.js"]


def test_prepare_chunks_saves_completed_etags_when_cancelled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_downloader: ChunkDownloader
) -> None:
    downloader = isolated_downloader
    downloader.max_workers = 2
    expected_etags = {"chunks/complete.js": '"complete-etag"'}
    content = b"const completed = true;"
    download_chunk = downloader.download_chunk

    async def run() -> None:
        complete = anyio.Event()

        async def handler(request: httpx2.Request) -> httpx2.Response:
            if request.url.path.endswith("/complete.js"):
                return httpx2.Response(200, headers={"ETag": expected_etags["chunks/complete.js"]}, content=content)
            await complete.wait()
            scope.cancel()
            await anyio.lowlevel.checkpoint()
            raise AssertionError("Cancellation did not interrupt the pending request")

        async def download(chunk_name: str) -> None:
            await download_chunk(chunk_name)
            complete.set()

        _mock_chunk_transport(monkeypatch, handler)
        monkeypatch.setattr(downloader, "download_chunk", download)
        with anyio.fail_after(5), anyio.CancelScope() as scope:
            await downloader.prepare_chunks({"chunks/complete.js", "chunks/cancel.js"})

        assert scope.cancelled_caught
        assert (tmp_path / "chunks/complete.js").read_bytes() == content
        assert await cache.load_chunk_etags(isolated_downloader.etag_file) == expected_etags

    anyio.run(run)


@pytest.mark.parametrize(
    ("header", "delay"),
    [
        ("120", 120),
        ("0", 1),
        ("Tue, 08 Dec 2026 14:02:00 +0200", 120),
        ("Tue, 08 Dec 2026 11:59:00 GMT", 1),
        (None, 60),
        ("invalid", 60),
        ("9" * 400, 60),
        ("Tue, 08 Dec 2026 12:02:00 -0000", 60),
    ],
)
def test_retry_after_sets_monotonic_deadline(resolver_clock: SimpleNamespace, header: str | None, delay: float) -> None:
    assert backoff.retry_at(header) == resolver_clock.now + delay


def _mock_chunk_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx2.Request], httpx2.Response]
    | Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]],
) -> None:
    client_type = httpx2.AsyncClient

    def client(**kwargs: Any) -> httpx2.AsyncClient:
        return client_type(**kwargs, transport=httpx2.MockTransport(handler), trust_env=False)

    monkeypatch.setattr(httpx2, "AsyncClient", client)


@pytest.fixture
def isolated_downloader(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ChunkDownloader:
    monkeypatch.setattr(download.GlobalConfig, "load", lambda: SimpleNamespace(proxy=None))
    return ChunkDownloader(tmp_path, tmp_path / "etag.json", max_workers=1)


@pytest.mark.parametrize(
    "cache_value",
    [
        b'{"chunks/cached.js":',
        b"\xff",
        b"[]",
        b'{"chunks/cached.js": 42}',
        PermissionError("cache access denied"),
    ],
)
def test_prepare_chunks_rebuilds_unreadable_or_invalid_etag_cache(
    monkeypatch: pytest.MonkeyPatch, isolated_downloader: ChunkDownloader, cache_value: bytes | OSError
) -> None:
    chunk_name = "chunks/cached.js"
    chunk_path = isolated_downloader.root / chunk_name
    chunk_path.parent.mkdir(parents=True)
    chunk_path.write_bytes(b"old chunk")
    if isinstance(cache_value, OSError):
        read_error = cache_value

        async def read_text(*_args: object, **_kwargs: object) -> str:
            raise read_error

        monkeypatch.setattr(cache.ayafileio, "read_text", read_text)
    else:
        isolated_downloader.etag_file.write_bytes(cache_value)

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert "If-None-Match" not in request.headers
        return httpx2.Response(200, headers={"ETag": '"fresh-etag"'}, content=b"fresh chunk")

    _mock_chunk_transport(monkeypatch, handler)
    anyio.run(isolated_downloader.prepare_chunks, {chunk_name})

    assert chunk_path.read_bytes() == b"fresh chunk"
    assert json.loads(isolated_downloader.etag_file.read_text(encoding="utf-8")) == {chunk_name: '"fresh-etag"'}


def test_prepare_chunks_revalidates_valid_etag_cache(
    monkeypatch: pytest.MonkeyPatch, isolated_downloader: ChunkDownloader
) -> None:
    chunk_name = "chunks/cached.js"
    chunk_path = isolated_downloader.root / chunk_name
    chunk_path.parent.mkdir(parents=True)
    chunk_path.write_bytes(b"cached chunk")
    etag = 'W/"cached-etag"'
    isolated_downloader.etag_file.write_text(json.dumps({chunk_name: etag}), encoding="utf-8")
    conditional_headers: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        conditional_headers.append(request.headers.get("If-None-Match"))
        return httpx2.Response(304)

    _mock_chunk_transport(monkeypatch, handler)
    anyio.run(isolated_downloader.prepare_chunks, {chunk_name})

    assert conditional_headers == [etag]
    assert chunk_path.read_bytes() == b"cached chunk"
    assert json.loads(isolated_downloader.etag_file.read_text(encoding="utf-8")) == {chunk_name: etag}


@pytest.mark.parametrize("cache_state", ["missing", "valid"])
def test_prepare_chunks_cleans_disk_independently_of_etag_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_downloader: ChunkDownloader, cache_state: str
) -> None:
    cache_dir = tmp_path / "cache"
    isolated_downloader.root = cache_dir
    isolated_downloader.etag_file = cache_dir / "etag.json"
    chunk_name = "chunks/current.js"
    current = cache_dir / chunk_name
    current.parent.mkdir(parents=True)
    current.write_bytes(b"current chunk")
    obsolete_names = ["chunks/stale.js", "nodes/untracked.js", "entry/stale.js"]
    for name in obsolete_names:
        path = cache_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"obsolete chunk")
    unrelated = cache_dir / "notes.txt"
    unrelated.write_bytes(b"keep notes")
    outside = tmp_path / "keep.js"
    outside.write_bytes(b"keep outside")

    if cache_state == "valid":
        isolated_downloader.etag_file.write_text(
            json.dumps(
                {
                    chunk_name: '"current-etag"',
                    "chunks/stale.js": '"stale-etag"',
                    "nodes/metadata-only.js": '"missing-file-etag"',
                    "notes.txt": '"unrelated-etag"',
                    "../keep.js": '"outside-etag"',
                }
            ),
            encoding="utf-8",
        )

    def handler(_request: httpx2.Request) -> httpx2.Response:
        assert current.read_bytes() == b"current chunk"
        return httpx2.Response(200, headers={"ETag": '"fresh-etag"'}, content=b"downloaded chunk")

    _mock_chunk_transport(monkeypatch, handler)
    anyio.run(isolated_downloader.prepare_chunks, {chunk_name})

    assert current.read_bytes() == b"downloaded chunk"
    for name in obsolete_names:
        assert not (cache_dir / name).exists()
    assert unrelated.read_bytes() == b"keep notes"
    assert outside.read_bytes() == b"keep outside"
    assert json.loads(isolated_downloader.etag_file.read_text(encoding="utf-8")) == {chunk_name: '"fresh-etag"'}


@pytest.mark.parametrize("link_kind", ["symlink", "junction"])
def test_linked_chunk_directory_is_never_traversed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_downloader: ChunkDownloader, link_kind: str
) -> None:
    root = tmp_path / "cache"
    root.mkdir()
    isolated_downloader.root = root
    isolated_downloader.etag_file = root / "etag.json"
    linked = root / "nodes"
    outside = tmp_path / "outside"
    if link_kind == "symlink":
        outside.mkdir()
        try:
            linked.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"Directory symlinks unavailable: {exc}")
    else:
        # Exercise the junction branch even on hosts without Windows reparse points.
        outside = linked
        outside.mkdir()
        monkeypatch.setattr(Path, "is_junction", lambda path: path == linked)
    source = b'const external=Object.assign({"./markdown/99.0.0.md":patch});'
    external_file = outside / "external.js"
    external_file.write_bytes(source)
    _mock_chunk_transport(monkeypatch, lambda _: httpx2.Response(200, content=b"local"))
    chunks = anyio.run(isolated_downloader.prepare_chunks, {"chunks/local.js"})
    assert external_file.read_bytes() == source
    assert chunks.read("chunks/local.js") == "local"
    assert chunks.match(re.compile("external")) is None
    with pytest.raises(ResolveFailed, match="patch version source not found"):
        find_patch_version(chunks)
    with pytest.raises(ResolveFailed, match="linked JS cache"):
        chunks.read("nodes/external.js")
    with pytest.raises(ExceptionGroup) as failure:
        anyio.run(isolated_downloader.prepare_chunks, {"nodes/external.js"})
    (leaf,) = flatten_exception_group(failure.value)
    assert isinstance(leaf, ResolveFailed)
    assert external_file.read_bytes() == source


@pytest.mark.parametrize(
    "linked_name", ["cache", "cache/etag.json", "cache/chunks/.target.js.tmp", "cache/chunks/target.js"]
)
def test_linked_cache_paths_do_not_expose_external_data(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_downloader: ChunkDownloader, linked_name: str
) -> None:
    root = tmp_path / "cache"
    isolated_downloader.root = root
    isolated_downloader.etag_file = root / "etag.json"
    linked = tmp_path / linked_name
    linked.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "is_junction", lambda path: path == linked)
    if linked == root:
        root.mkdir()
        protected_file = root / "etag.json"
    else:
        protected_file = linked
    original = b'{"chunks/target.js":"external"}'
    protected_file.write_bytes(original)
    if linked == root or linked == isolated_downloader.etag_file:
        assert anyio.run(cache.load_chunk_etags, isolated_downloader.etag_file) == {}
        anyio.run(cache.save_chunk_etags, isolated_downloader.etag_file, {})
    if linked != isolated_downloader.etag_file:
        with pytest.raises(ResolveFailed, match="linked JS cache"):
            anyio.run(isolated_downloader.download_chunk, "chunks/target.js")
    assert protected_file.read_bytes() == original


@pytest.mark.usefixtures("retry_delays")
@pytest.mark.parametrize("download_fails", [False, True])
def test_prepare_chunks_preserves_download_outcome_when_etag_save_fails(
    monkeypatch: pytest.MonkeyPatch, isolated_downloader: ChunkDownloader, download_fails: bool
) -> None:
    write_error = PermissionError("cache write denied")
    download_errors: list[httpx2.RequestError] = []
    warnings: list[BaseException] = []

    replace = Path.replace

    def reject_metadata(path: Path, target: str | Path) -> Path:
        if target == isolated_downloader.etag_file:
            raise write_error
        return replace(path, target)

    unlink = Path.unlink

    def fail_cleanup(path: Path, *, missing_ok: bool = False) -> None:
        if path.name.startswith(".etag."):
            raise PermissionError("temporary file is busy")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_cleanup)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if download_fails:
            error = httpx2.RequestError("download failed", request=request)
            download_errors.append(error)
            raise error
        return httpx2.Response(200, headers={"ETag": '"fresh-etag"'}, content=b"completed chunk")

    def capture_warning(message: Any) -> None:
        record = message.record
        if record["level"].name == "WARNING" and record["exception"] is not None:
            warnings.append(record["exception"].value)

    monkeypatch.setattr(Path, "replace", reject_metadata)
    _mock_chunk_transport(monkeypatch, handler)
    sink = logger.add(capture_warning, level="WARNING", diagnose=False)
    try:
        if download_fails:
            with pytest.raises(ExceptionGroup) as exc_info:
                anyio.run(isolated_downloader.prepare_chunks, {"chunks/target.js"})
            (error,) = flatten_exception_group(exc_info.value)
            assert isinstance(error, ResolveTemporarilyUnavailable)
            assert error.__cause__ is download_errors[-1]
        else:
            chunks = anyio.run(isolated_downloader.prepare_chunks, {"chunks/target.js"})
            assert chunks.read("chunks/target.js") == "completed chunk"
        assert write_error in warnings
    finally:
        logger.remove(sink)


@pytest.mark.parametrize("operation", ["read", "write"])
def test_etag_cache_io_propagates_cancellation(
    monkeypatch: pytest.MonkeyPatch, isolated_downloader: ChunkDownloader, operation: str
) -> None:
    async def run() -> None:
        async def cache_io(*_args: object, **_kwargs: object) -> None:
            scope.cancel()
            await anyio.lowlevel.checkpoint()
            raise AssertionError("Cancellation did not interrupt cache I/O")

        with anyio.CancelScope() as scope:
            if operation == "read":
                monkeypatch.setattr(cache.ayafileio, "read_text", cache_io)
                await cache.load_chunk_etags(isolated_downloader.etag_file)
            else:
                scope.cancel()
                await cache.save_chunk_etags(isolated_downloader.etag_file, {"chunks/target.js": '"etag"'})
        assert scope.cancelled_caught

    anyio.run(run)
    assert not isolated_downloader.etag_file.exists()


@pytest.mark.parametrize(
    ("status", "header", "attempts", "delay"),
    [
        (401, None, 1, 60),
        (403, None, 1, 60),
        (429, None, 1, 60),
        (302, "120", 1, 120),
        (404, "120", 1, 120),
        (503, "120", 1, 120),
        (500, "", 1, 60),
        (500, None, 4, 60),
    ],
)
def test_chunk_http_failures_preserve_shared_backoff(
    monkeypatch: pytest.MonkeyPatch,
    isolated_downloader: ChunkDownloader,
    resolver_clock: SimpleNamespace,
    retry_delays: list[float],
    status: int,
    header: str | None,
    attempts: int,
    delay: float,
) -> None:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(status, headers={"Retry-After": header} if header is not None else {})

    _mock_chunk_transport(monkeypatch, handler)
    with pytest.raises(ExceptionGroup) as exc_info:
        anyio.run(isolated_downloader.prepare_chunks, {"chunks/blocked.js"})

    (error,) = flatten_exception_group(exc_info.value)
    assert isinstance(error, ResolveTemporarilyUnavailable)
    assert error.resource == "chunks/blocked.js"
    assert error.status == status
    assert error.retry_at == resolver_clock.now + delay
    assert isinstance(error.__cause__, httpx2.HTTPStatusError)
    assert len(requests) == attempts
    assert retry_delays == [1] * (attempts - 1)


def test_chunk_network_failure_enters_backoff_after_bounded_retries(
    monkeypatch: pytest.MonkeyPatch,
    isolated_downloader: ChunkDownloader,
    resolver_clock: SimpleNamespace,
    retry_delays: list[float],
) -> None:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        raise httpx2.RequestError("network unavailable", request=request)

    _mock_chunk_transport(monkeypatch, handler)
    with pytest.raises(ExceptionGroup) as exc_info:
        anyio.run(isolated_downloader.prepare_chunks, {"chunks/unavailable.js"})

    (error,) = flatten_exception_group(exc_info.value)
    assert isinstance(error, ResolveTemporarilyUnavailable)
    assert error.status is None
    assert error.retry_at == resolver_clock.now + 60
    assert isinstance(error.__cause__, httpx2.RequestError)
    assert len(requests) == 4
    assert retry_delays == [1, 1, 1]
