import json
import re
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import httpx2
import pytest

import app.wplace.resolver as resolver
from app.exception import ResolveFailed, ResolveTemporarilyUnavailable
from app.wplace.resolver import ChunkDownloader, Chunks, find_patch_version
from app.wplace.script_data import ResolvedJs


def make_chunks(tmp_path: Path, source: str) -> Chunks:
    root = tmp_path / "chunks"
    chunk_dir = root / "chunks"
    chunk_dir.mkdir(parents=True)
    (chunk_dir / "fixture.js").write_text(source, encoding="utf-8")
    return Chunks(root)


def test_find_patch_version_uses_markdown_map_and_numeric_order(tmp_path: Path) -> None:
    chunks = make_chunks(
        tmp_path,
        """
        const releaseProse = "See ./markdown/99.99.99.md; version 99.99.99 is mentioned here.";
        const unrelated = { version: "100.0.0" };
        var renamedResult = renamedHelper(Object.entries(Object.assign({
            './markdown/1.9.9 - Earlier.md': earlierPatch,
            "./markdown/1.10.0 - Latest.md": latestPatch
        })));
        """,
    )

    assert find_patch_version(chunks) == "1.10.0"


def test_find_patch_version_accepts_declaration_start_and_single_entry_map(tmp_path: Path) -> None:
    chunks = make_chunks(
        tmp_path,
        """
        var arbitraryResult = arbitraryHelper(Object.assign({
            `./markdown/1.7.5 - WPlace.md`: patchModule,
          }
        }));
        """,
    )

    assert find_patch_version(chunks) == "1.7.5"


def test_find_patch_version_ignores_quoted_map_examples(tmp_path: Path) -> None:
    chunks = make_chunks(
        tmp_path,
        r"""
        const example = `Object.assign({"./markdown/99.0.0.md": prose})`;
        const patches = Object.assign({
            "./markdown/1.7.5 - \"Quoted\" title.md": patch
        });
        """,
    )

    assert find_patch_version(chunks) == "1.7.5"


@pytest.mark.parametrize(
    "source",
    [
        'const release = "version 1.7.5";',
        'const unrelated = Object.assign({"./other/1.7.5.md": patch});',
        'const malformed = Object.assign({"./markdown/1.7.md": patch});',
    ],
)
def test_find_patch_version_rejects_missing_or_malformed_sources(tmp_path: Path, source: str) -> None:
    with pytest.raises(ResolveFailed):
        find_patch_version(make_chunks(tmp_path, source))


@pytest.fixture
def retry_delays(monkeypatch: pytest.MonkeyPatch, resolver_clock: SimpleNamespace) -> list[float]:
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)
        resolver_clock.now += delay
        await anyio.lowlevel.checkpoint()

    monkeypatch.setattr(resolver.anyio, "sleep", sleep)
    return delays


@pytest.mark.parametrize("healthy_duration", [0.0, 0.5, 2.0])
def test_download_worker_runs_ready_chunks_before_waiting_for_retries(
    monkeypatch: pytest.MonkeyPatch,
    healthy_duration: float,
    retry_delays: list[float],
    resolver_clock: SimpleNamespace,
) -> None:
    downloader = ChunkDownloader(max_workers=1)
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
    downloader = ChunkDownloader(max_workers=1)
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
    downloader = ChunkDownloader(max_workers=1)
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

            monkeypatch.setattr(resolver.anyio, "sleep", cancel_retry)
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
        assert await resolver.load_chunk_etags() == expected_etags

    anyio.run(run)


@pytest.fixture
def resolver_clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    clock = SimpleNamespace(now=100.0, wall=datetime(2026, 12, 8, 12, tzinfo=UTC).timestamp())
    monkeypatch.setattr(resolver, "time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.wall))
    monkeypatch.setattr(resolver, "_resolve_cache", None)
    monkeypatch.setattr(resolver, "_resolve_cooldown", None)
    return clock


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
    assert resolver._retry_at(header) == resolver_clock.now + delay


def _mock_chunk_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx2.Request], httpx2.Response]
    | Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]],
) -> None:
    client_type = httpx2.AsyncClient

    def client(**kwargs: Any) -> httpx2.AsyncClient:
        return client_type(**kwargs, transport=httpx2.MockTransport(handler), trust_env=False)

    monkeypatch.setattr(resolver.httpx2, "AsyncClient", client)


@pytest.fixture
def isolated_downloader(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ChunkDownloader:
    monkeypatch.setattr(resolver, "CHUNKS_DIR", tmp_path)
    monkeypatch.setattr(resolver, "CHUNK_ETAG_FILE", tmp_path / "etag.json")
    monkeypatch.setattr(resolver.GlobalConfig, "load", lambda: SimpleNamespace(proxy=None))
    return ChunkDownloader(max_workers=1)


@pytest.mark.parametrize(
    "cache",
    [
        b'{"chunks/cached.js":',
        b"\xff",
        b"[]",
        b'{"chunks/cached.js": 42}',
        PermissionError("cache access denied"),
    ],
)
def test_prepare_chunks_rebuilds_unreadable_or_invalid_etag_cache(
    monkeypatch: pytest.MonkeyPatch, isolated_downloader: ChunkDownloader, cache: bytes | OSError
) -> None:
    chunk_name = "chunks/cached.js"
    chunk_path = resolver.CHUNKS_DIR / chunk_name
    chunk_path.parent.mkdir(parents=True)
    chunk_path.write_bytes(b"old chunk")
    if isinstance(cache, OSError):
        read_error = cache

        async def read_text(*_args: object, **_kwargs: object) -> str:
            raise read_error

        monkeypatch.setattr(resolver.ayafileio, "read_text", read_text)
    else:
        resolver.CHUNK_ETAG_FILE.write_bytes(cache)

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert "If-None-Match" not in request.headers
        return httpx2.Response(200, headers={"ETag": '"fresh-etag"'}, content=b"fresh chunk")

    _mock_chunk_transport(monkeypatch, handler)
    anyio.run(isolated_downloader.prepare_chunks, {chunk_name})

    assert chunk_path.read_bytes() == b"fresh chunk"
    assert json.loads(resolver.CHUNK_ETAG_FILE.read_text(encoding="utf-8")) == {chunk_name: '"fresh-etag"'}


def test_prepare_chunks_revalidates_valid_etag_cache(
    monkeypatch: pytest.MonkeyPatch, isolated_downloader: ChunkDownloader
) -> None:
    chunk_name = "chunks/cached.js"
    chunk_path = resolver.CHUNKS_DIR / chunk_name
    chunk_path.parent.mkdir(parents=True)
    chunk_path.write_bytes(b"cached chunk")
    etag = 'W/"cached-etag"'
    resolver.CHUNK_ETAG_FILE.write_text(json.dumps({chunk_name: etag}), encoding="utf-8")
    conditional_headers: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        conditional_headers.append(request.headers.get("If-None-Match"))
        return httpx2.Response(304)

    _mock_chunk_transport(monkeypatch, handler)
    anyio.run(isolated_downloader.prepare_chunks, {chunk_name})

    assert conditional_headers == [etag]
    assert chunk_path.read_bytes() == b"cached chunk"
    assert json.loads(resolver.CHUNK_ETAG_FILE.read_text(encoding="utf-8")) == {chunk_name: etag}


@pytest.mark.parametrize("cache_state", ["missing", "valid"])
def test_prepare_chunks_cleans_disk_independently_of_etag_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_downloader: ChunkDownloader, cache_state: str
) -> None:
    cache_dir = tmp_path / "cache"
    monkeypatch.setattr(resolver, "CHUNKS_DIR", cache_dir)
    monkeypatch.setattr(resolver, "CHUNK_ETAG_FILE", cache_dir / "etag.json")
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
        resolver.CHUNK_ETAG_FILE.write_text(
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
    assert json.loads(resolver.CHUNK_ETAG_FILE.read_text(encoding="utf-8")) == {chunk_name: '"fresh-etag"'}


@pytest.mark.parametrize("link_kind", ["symlink", "junction"])
def test_linked_chunk_directory_is_never_traversed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_downloader: ChunkDownloader, link_kind: str
) -> None:
    root = tmp_path / "cache"
    root.mkdir()
    monkeypatch.setattr(resolver, "CHUNKS_DIR", root)
    monkeypatch.setattr(resolver, "CHUNK_ETAG_FILE", root / "etag.json")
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
    (leaf,) = resolver.flatten_exception_group(failure.value)
    assert isinstance(leaf, ResolveFailed)
    assert external_file.read_bytes() == source


@pytest.mark.parametrize(
    "linked_name", ["cache", "cache/etag.json", "cache/chunks/.target.js.tmp", "cache/chunks/target.js"]
)
def test_linked_cache_paths_do_not_expose_external_data(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_downloader: ChunkDownloader, linked_name: str
) -> None:
    root = tmp_path / "cache"
    monkeypatch.setattr(resolver, "CHUNKS_DIR", root)
    monkeypatch.setattr(resolver, "CHUNK_ETAG_FILE", root / "etag.json")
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
    if linked == root or linked == resolver.CHUNK_ETAG_FILE:
        assert anyio.run(resolver.load_chunk_etags) == {}
        anyio.run(resolver.save_chunk_etags, {})
    if linked != resolver.CHUNK_ETAG_FILE:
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
        if target == resolver.CHUNK_ETAG_FILE:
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
    sink = resolver.logger.add(capture_warning, level="WARNING", diagnose=False)
    try:
        if download_fails:
            with pytest.raises(ExceptionGroup) as exc_info:
                anyio.run(isolated_downloader.prepare_chunks, {"chunks/target.js"})
            (error,) = resolver.flatten_exception_group(exc_info.value)
            assert isinstance(error, ResolveTemporarilyUnavailable)
            assert error.__cause__ is download_errors[-1]
        else:
            chunks = anyio.run(isolated_downloader.prepare_chunks, {"chunks/target.js"})
            assert chunks.read("chunks/target.js") == "completed chunk"
        assert write_error in warnings
    finally:
        resolver.logger.remove(sink)


@pytest.mark.parametrize("operation", ["read", "write"])
@pytest.mark.usefixtures("isolated_downloader")
def test_etag_cache_io_propagates_cancellation(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    async def run() -> None:
        async def cache_io(*_args: object, **_kwargs: object) -> None:
            scope.cancel()
            await anyio.lowlevel.checkpoint()
            raise AssertionError("Cancellation did not interrupt cache I/O")

        with anyio.CancelScope() as scope:
            if operation == "read":
                monkeypatch.setattr(resolver.ayafileio, "read_text", cache_io)
                await resolver.load_chunk_etags()
            else:
                scope.cancel()
                await resolver.save_chunk_etags({"chunks/target.js": '"etag"'})
        assert scope.cancelled_caught

    anyio.run(run)
    assert not resolver.CHUNK_ETAG_FILE.exists()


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

    (error,) = resolver.flatten_exception_group(exc_info.value)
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

    (error,) = resolver.flatten_exception_group(exc_info.value)
    assert isinstance(error, ResolveTemporarilyUnavailable)
    assert error.status is None
    assert error.retry_at == resolver_clock.now + 60
    assert isinstance(error.__cause__, httpx2.RequestError)
    assert len(requests) == 4
    assert retry_delays == [1, 1, 1]


def _mock_discovery_browser(monkeypatch: pytest.MonkeyPatch, page: Any) -> list[Any]:
    closed: list[Any] = []

    @asynccontextmanager
    async def managed(value: Any) -> AsyncGenerator[Any]:
        try:
            yield value
        finally:
            closed.append(value)

    async def new_page() -> Any:
        return managed(page)

    async def new_context() -> Any:
        return managed(SimpleNamespace(new_page=new_page))

    monkeypatch.setattr(resolver, "get_browser", lambda **_kwargs: managed(SimpleNamespace(new_context=new_context)))
    return closed


@pytest.mark.parametrize("stage", ["navigation", "page", "dependency"])
def test_discovery_defers_and_closes_context_on_external_failure(
    monkeypatch: pytest.MonkeyPatch, resolver_clock: SimpleNamespace, stage: str
) -> None:
    resource = (
        "https://wplace.live/_app/immutable/nodes/blocked.js" if stage == "dependency" else "https://wplace.live/"
    )

    async def goto(_url: str, **_kwargs: object) -> Any:
        if stage == "navigation":
            raise resolver.PlaywrightError("navigation failed")
        return SimpleNamespace(ok=stage == "dependency", status=429, headers={"retry-after": "120"})

    async def ready(*_args: object, **_kwargs: object) -> None:
        pass

    async def evaluate(_script: str) -> object:
        return {"chunk_names": [], "resource": resource, "status": 429, "retry_after": "120"}

    page = SimpleNamespace(goto=goto, wait_for_load_state=ready, wait_for_selector=ready, evaluate=evaluate)
    closed = _mock_discovery_browser(monkeypatch, page)
    with pytest.raises(ResolveTemporarilyUnavailable) as exc_info:
        anyio.run(ChunkDownloader.find_chunk_names)

    assert page in closed
    assert exc_info.value.resource == resource
    assert exc_info.value.status == (None if stage == "navigation" else 429)
    assert exc_info.value.retry_at == resolver_clock.now + (60 if stage == "navigation" else 120)
    if stage == "navigation":
        assert isinstance(exc_info.value.__cause__, resolver.PlaywrightError)


def test_discovery_timeout_closes_page_and_enters_shared_cooldown(
    monkeypatch: pytest.MonkeyPatch, resolver_clock: SimpleNamespace
) -> None:
    monkeypatch.setattr(resolver, "CHUNK_DISCOVERY_TIMEOUT", 0)
    evaluations = 0

    async def goto(_url: str, **_kwargs: object) -> Any:
        return SimpleNamespace(ok=True)

    async def ready(*_args: object, **_kwargs: object) -> None:
        pass

    async def evaluate(_script: str) -> None:
        nonlocal evaluations
        evaluations += 1
        await anyio.Event().wait()

    page = SimpleNamespace(goto=goto, wait_for_load_state=ready, wait_for_selector=ready, evaluate=evaluate)
    closed = _mock_discovery_browser(monkeypatch, page)

    async def run() -> None:
        with anyio.fail_after(5):
            with pytest.raises(ExceptionGroup) as exc_info:
                await resolver.resolve_js()

            (error,) = resolver.flatten_exception_group(exc_info.value)
            assert isinstance(error, ResolveTemporarilyUnavailable)
            assert isinstance(error.__cause__, TimeoutError)
            assert error.resource == "https://wplace.live/"
            assert error.retry_at == resolver_clock.now + 60
            assert page in closed

            with pytest.raises(ResolveTemporarilyUnavailable) as cooldown_info:
                await resolver.resolve_js()
            assert cooldown_info.value.retry_at == error.retry_at
            assert evaluations == 1

    anyio.run(run)


def _resolvable_chunks(tmp_path: Path) -> Chunks:
    return make_chunks(
        tmp_path,
        """
        import {painter as paintObj} from "./source.js";
        await paintObj.paint([]);
        function wrapper(data){return send({type:"paintPixels",data:data})}
        var ignored=0,seasonNum=state.seasons.length-1;
        export {wrapper as worker, seasonNum as season};
        const patches=Object.assign({"./markdown/1.2.3.md":patch});
        """,
    )


def test_resolver_shares_cooldown_then_refreshes_once_for_concurrent_users(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, resolver_clock: SimpleNamespace
) -> None:
    chunks = _resolvable_chunks(tmp_path)
    calls = 0

    async def run() -> None:
        refresh_started = anyio.Event()
        release_refresh = anyio.Event()

        async def download(_cls: type[ChunkDownloader]) -> Chunks:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ExceptionGroup(
                    "concurrent HTTP failures",
                    [
                        ResolveTemporarilyUnavailable("chunks/a.js", status=429, retry_at=160),
                        ResolveTemporarilyUnavailable("chunks/b.js", status=429, retry_at=220),
                    ],
                )
            refresh_started.set()
            await release_refresh.wait()
            return chunks

        monkeypatch.setattr(ChunkDownloader, "download", classmethod(download))
        with pytest.raises(ExceptionGroup):
            await resolver.resolve_js()

        resolver_clock.now = 219
        with pytest.raises(ResolveTemporarilyUnavailable) as exc_info:
            await resolver.resolve_js()
        assert exc_info.value.retry_at == 220
        assert exc_info.value.resource == "chunks/b.js"
        assert calls == 1

        resolver_clock.now = 220
        results: list[ResolvedJs] = []

        async def resolve_for_user() -> None:
            results.append(await resolver.resolve_js())

        with anyio.fail_after(5):
            async with anyio.create_task_group() as group:
                for _ in range(3):
                    group.start_soon(resolve_for_user)
                await refresh_started.wait()
                release_refresh.set()

        assert cast("int", calls) == 2
        assert [result.patch_version for result in results] == ["1.2.3"] * 3
        modules = results[0].modules
        assert modules.painter.export_name == "painter"
        assert modules.painter.module_path.endswith("/chunks/source.js")
        assert modules.worker.export_name == "worker"
        assert modules.season.export_name == "season"
        assert modules.worker.module_path == modules.season.module_path == chunks.url("chunks/fixture.js")

    anyio.run(run)


@pytest.mark.usefixtures("resolver_clock")
def test_cancelled_resolution_does_not_create_shared_backoff(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    chunks = _resolvable_chunks(tmp_path)
    calls = 0

    async def run() -> None:
        async def download(_cls: type[ChunkDownloader]) -> Chunks:
            nonlocal calls
            calls += 1
            if calls == 1:
                scope.cancel()
                await anyio.lowlevel.checkpoint()
            return chunks

        monkeypatch.setattr(ChunkDownloader, "download", classmethod(download))
        with anyio.CancelScope() as scope:
            await resolver.resolve_js()
        assert scope.cancelled_caught
        assert (await resolver.resolve_js()).patch_version == "1.2.3"
        assert calls == 2

    anyio.run(run)
