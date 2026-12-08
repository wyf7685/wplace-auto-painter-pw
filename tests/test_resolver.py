from collections import deque
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

import app.wplace.resolver as resolver
from app.exception import ResolveFailed
from app.wplace.resolver import ChunkDownloader, Chunks, find_patch_version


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
        'const malformed = Object.assign({"./markdown/not-a-version.md": patch});',
        'const malformed = Object.assign({"./markdown/1.7.md": patch});',
    ],
)
def test_find_patch_version_rejects_missing_or_malformed_sources(tmp_path: Path, source: str) -> None:
    with pytest.raises(ResolveFailed):
        find_patch_version(make_chunks(tmp_path, source))


@pytest.fixture
def retry_delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)
        await anyio.lowlevel.checkpoint()

    monkeypatch.setattr(resolver.anyio, "sleep", sleep)
    return delays


@pytest.mark.parametrize("failures", [1, 3])
def test_download_worker_retries_at_queue_tail(
    monkeypatch: pytest.MonkeyPatch, failures: int, retry_delays: list[float]
) -> None:
    downloader = ChunkDownloader(max_workers=1)
    calls: list[str] = []
    completed: list[str] = []
    attempts = 0

    async def download(chunk_name: str) -> None:
        nonlocal attempts
        calls.append(chunk_name)
        if chunk_name == "chunks/retry.js":
            attempts += 1
            if attempts <= failures:
                raise OSError("temporary download failure")
        completed.append(chunk_name)

    monkeypatch.setattr(downloader, "download_chunk", download)
    queue = deque([("chunks/retry.js", 0), ("chunks/healthy.js", 0)])
    anyio.run(downloader.download_worker, queue)

    assert calls == ["chunks/retry.js", "chunks/healthy.js"] + ["chunks/retry.js"] * failures
    assert completed == ["chunks/healthy.js", "chunks/retry.js"]
    assert retry_delays == [1] * failures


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
    queue = deque([("chunks/broken.js", 0), ("chunks/healthy.js", 0)])
    with pytest.raises(OSError, match="attempt 3") as exc_info:
        anyio.run(downloader.download_worker, queue)

    assert exc_info.value is errors[-1]
    assert attempts == 4
    assert completed == ["chunks/healthy.js"]
    assert retry_delays == [1, 1, 1]


def test_prepare_chunks_retries_after_other_workers_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, retry_delays: list[float]
) -> None:
    monkeypatch.setattr(resolver, "CHUNKS_DIR", tmp_path)
    monkeypatch.setattr(resolver, "CHUNK_ETAG_FILE", tmp_path / "etag.json")
    monkeypatch.setattr(resolver.Config, "load", lambda: SimpleNamespace(proxy=None))
    downloader = ChunkDownloader(max_workers=2)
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
    monkeypatch: pytest.MonkeyPatch, cancel_during_retry: bool
) -> None:
    downloader = ChunkDownloader(max_workers=1)
    calls: list[str] = []
    queue = deque([("chunks/cancel.js", 0), ("chunks/healthy.js", 0)])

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
    assert list(queue) == [("chunks/healthy.js", 0)]


def test_prepare_chunks_saves_completed_etags_when_cancelled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(resolver, "CHUNKS_DIR", tmp_path)
    monkeypatch.setattr(resolver, "CHUNK_ETAG_FILE", tmp_path / "etag.json")
    monkeypatch.setattr(resolver.Config, "load", lambda: SimpleNamespace(proxy=None))
    downloader = ChunkDownloader(max_workers=2)
    expected_etags = {"chunks/complete.js": '"complete-etag"'}

    async def run() -> None:
        complete = anyio.Event()

        async def download(chunk_name: str) -> None:
            if chunk_name == "chunks/complete.js":
                downloader.etags[chunk_name] = expected_etags[chunk_name]
                complete.set()
                return
            await complete.wait()
            scope.cancel()
            await anyio.lowlevel.checkpoint()

        monkeypatch.setattr(downloader, "download_chunk", download)
        with anyio.fail_after(5), anyio.CancelScope() as scope:
            await downloader.prepare_chunks({"chunks/complete.js", "chunks/cancel.js"})

        assert scope.cancelled_caught
        assert await resolver.load_chunk_etags() == expected_etags

    anyio.run(run)
