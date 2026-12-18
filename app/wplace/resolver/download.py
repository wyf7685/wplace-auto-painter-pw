import time
from heapq import heapify, heappop, heappush
from pathlib import Path

lazy import anyio
lazy import ayafileio
lazy import httpx2

lazy from app.config import GlobalConfig
lazy from app.exception import ResolveTemporarilyUnavailable
lazy from app.log import escape_tag, logger
lazy from app.proxy import proxy_url

from .backoff import temporarily_unavailable
from .cache import (
    IMMUTABLE_BASE_URL,
    Chunks,
    UnsafeChunkPath,
    iter_chunk_files,
    load_chunk_etags,
    reject_link,
    safe_chunk_path,
    save_chunk_etags,
    valid_header_value,
)

MAX_CHUNK_RETRIES = 3
CHUNK_RETRY_DELAY = 1


class ChunkDownloader:
    def __init__(self, root: Path, etag_file: Path, max_workers: int) -> None:
        self._client: httpx2.AsyncClient | None = None
        self.root = root
        self.etag_file = etag_file
        self.max_workers = max_workers
        self.downloaded = 0
        self.etags: dict[str, str] = {}

    @classmethod
    def for_chunks(cls, root: Path, etag_file: Path, chunk_names: set[str]) -> ChunkDownloader:
        max_workers = max(4, min(64, (len(chunk_names) + 7) // 8))
        logger.opt(colors=True).debug(
            f"Downloading <y>{len(chunk_names)}</> JS chunks with <y>{max_workers}</> workers"
        )
        return cls(root, etag_file, max_workers)

    @property
    def client(self) -> httpx2.AsyncClient:
        if self._client is None:
            raise RuntimeError("ChunkDownloader client accessed before initialization")
        return self._client

    async def download_chunk(self, chunk_name: str) -> None:
        chunk_path = safe_chunk_path(self.root, chunk_name)
        temp_path = chunk_path.with_name(f".{chunk_path.name}.tmp")
        reject_link(temp_path)
        chunk_path.parent.mkdir(parents=True, exist_ok=True)

        etag_cached = self.etags.get(chunk_name)
        headers = (
            {"If-None-Match": etag_cached}
            if etag_cached and valid_header_value(etag_cached) and chunk_path.exists() and chunk_path.stat().st_size > 0
            else {}
        )
        url = f"{IMMUTABLE_BASE_URL}{chunk_name}"

        try:
            async with self.client.stream("GET", url, headers=headers) as response:
                if response.status_code == 304:
                    return
                response.raise_for_status()
                logger.opt(colors=True).debug(f"Downloading JS chunk: <i><c>{escape_tag(chunk_name)}</></>")
                async with ayafileio.open(temp_path, "wb") as file:
                    async for chunk in response.aiter_bytes(1024 * 1024):
                        await file.write(chunk)

            temp_path.replace(chunk_path)
            etag = response.headers.get("ETag")
            if etag and valid_header_value(etag):
                self.etags[chunk_name] = etag
            else:
                self.etags.pop(chunk_name, None)
            self.downloaded += 1
        finally:
            temp_path.unlink(missing_ok=True)

    async def download_worker(self, queue: list[tuple[float, str, int]]) -> None:
        """Process ready chunks before waiting for scheduled retries."""
        while queue:
            ready_at, chunk_name, retries = heappop(queue)
            delay = ready_at - time.monotonic()
            if delay > 0:
                await anyio.sleep(delay)
            try:
                await self.download_chunk(chunk_name)
            except UnsafeChunkPath, ResolveTemporarilyUnavailable:
                raise
            except Exception as exc:
                status = None
                retry_after = None
                if isinstance(exc, httpx2.HTTPStatusError):
                    status = exc.response.status_code
                    retry_after = exc.response.headers.get("retry-after")
                    if retry_after is not None or status in {401, 403, 429}:
                        raise temporarily_unavailable(chunk_name, status=status, retry_after=retry_after) from exc
                retries += 1
                if retries > MAX_CHUNK_RETRIES:
                    logger.opt(colors=True).exception(
                        f"Failed to download JS chunk: <i><c>{escape_tag(chunk_name)}</></>"
                    )
                    if isinstance(exc, httpx2.RequestError | httpx2.HTTPStatusError):
                        raise temporarily_unavailable(chunk_name, status=status, retry_after=retry_after) from exc
                    raise
                logger.opt(colors=True).debug(
                    f"Requeuing JS chunk <i><c>{escape_tag(chunk_name)}</></> "
                    f"(retry {retries}/{MAX_CHUNK_RETRIES}): {escape_tag(repr(exc))}"
                )
                heappush(queue, (time.monotonic() + CHUNK_RETRY_DELAY, chunk_name, retries))

    async def prepare_chunks(self, chunk_names: set[str]) -> Chunks:
        reject_link(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.etags = await load_chunk_etags(self.etag_file)
        for chunk_name in self.etags.keys() - chunk_names:
            del self.etags[chunk_name]
        for chunk_path in iter_chunk_files(self.root):
            if chunk_path.relative_to(self.root).as_posix() not in chunk_names:
                chunk_path.unlink(missing_ok=True)

        queue = [(0.0, chunk_name, 0) for chunk_name in chunk_names]
        heapify(queue)
        try:
            async with (
                httpx2.AsyncClient(proxy=proxy_url(GlobalConfig.load().proxy), timeout=30) as self._client,
                anyio.create_task_group() as tg,
            ):
                for _ in range(self.max_workers):
                    tg.start_soon(self.download_worker, queue)
        finally:
            with anyio.CancelScope(shield=True):
                await save_chunk_etags(self.etag_file, self.etags)

        logger.opt(colors=True).debug(
            f"Prepared JS chunks, <y>{self.downloaded}</> downloaded, <y>{len(chunk_names) - self.downloaded}</> cached"
        )
        return Chunks(self.root)
