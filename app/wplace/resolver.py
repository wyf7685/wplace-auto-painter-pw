import re
from dataclasses import dataclass
lazy import math
lazy import posixpath
lazy import time
lazy from collections.abc import Iterator
lazy from email.utils import parsedate_to_datetime
lazy from heapq import heapify, heappop, heappush
lazy from pathlib import Path

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError
lazy import anyio
lazy import anyio.to_thread
lazy import ayafileio
lazy import httpx2
lazy from playwright.async_api import Error as PlaywrightError
lazy from playwright.async_api import Page

from app.const import DATA_DIR
from app.exception import ResolveFailed
from app.utils import flatten_exception_group, with_semaphore
lazy from app.browser import get_browser
lazy from app.config import GlobalConfig
lazy from app.config_storage import write_document
lazy from app.exception import ResolveTemporarilyUnavailable
lazy from app.log import escape_tag, logger
lazy from app.proxy import proxy_url
lazy from app.wplace.script_data import ModuleReference, ResolvedJs, ScriptModules

CHUNKS_DIR = DATA_DIR / "js_chunks"
CHUNK_ETAG_FILE = CHUNKS_DIR / "etag.json"
# Chunk URLs are content-hashed; avoid browser startup on every painting cycle.
JS_RESOLUTION_CACHE_TTL = 60 * 60
CHUNK_DISCOVERY_TIMEOUT = 30
MAX_CHUNK_RETRIES = 3
CHUNK_RETRY_DELAY = 1
RESOLVE_RETRY_DELAY = 60

_CHUNK_ETAGS_ADAPTER = TypeAdapter(dict[str, str], config=ConfigDict(hide_input_in_errors=True))
_SAFE_CHUNK_NAME_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*/[A-Za-z0-9_-][A-Za-z0-9._-]*\.js\Z")
_WINDOWS_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)


@dataclass(frozen=True, slots=True)
class _ResolveCooldown:
    resource: str
    retry_at: float
    status: int | None


class _ChunkDiscoveryResult(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    chunk_names: list[str]
    resource: str | None = None
    status: int | None = None
    retry_after: str | None = None


def _retry_at(retry_after: str | None) -> float:
    delay = float(RESOLVE_RETRY_DELAY)
    if retry_after is not None:
        value = retry_after.strip()
        try:
            if re.fullmatch(r"[0-9]+", value):
                delay = float(value)
            else:
                date = parsedate_to_datetime(value)
                if date.tzinfo is not None:
                    delay = date.timestamp() - time.time()
        except ValueError, OverflowError:
            pass
    if not math.isfinite(delay):
        delay = float(RESOLVE_RETRY_DELAY)
    return time.monotonic() + max(CHUNK_RETRY_DELAY, delay)


def _temporarily_unavailable(
    resource: str, *, status: int | None = None, retry_after: str | None = None
) -> ResolveTemporarilyUnavailable:
    return ResolveTemporarilyUnavailable(resource, retry_at=_retry_at(retry_after), status=status)


class _UnsafeChunkPath(ResolveFailed):
    """An unsafe local path cannot be repaired by retrying the download."""


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _reject_link(path: Path) -> None:
    if _linked(path):
        raise _UnsafeChunkPath(f"Refusing linked JS cache path: {path}")


def iter_chunk_files(root: Path) -> Iterator[Path]:
    # Check each directory before descending; a two-component glob follows links.
    if _linked(root) or not root.is_dir():
        return
    for directory in root.iterdir():
        if _linked(directory) or not directory.is_dir():
            continue
        for path in directory.glob("*.js"):
            if not _linked(path) and path.is_file():
                yield path


def _chunk_path(root: Path, name: str) -> Path:
    directory, _, filename = name.partition("/")
    stem = filename.removesuffix(".js").split(".", 1)[0].lower()
    if (
        _SAFE_CHUNK_NAME_RE.fullmatch(name) is None
        or ".." in name
        or directory.split(".", 1)[0].lower() in _WINDOWS_RESERVED_STEMS
        or stem in _WINDOWS_RESERVED_STEMS
    ):
        raise _UnsafeChunkPath(f"Invalid JS chunk path: {name}")
    path = root / name
    _reject_link(root)
    _reject_link(path.parent)
    _reject_link(path)
    return path


def _valid_header_value(value: str) -> bool:
    return bool(value) and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


async def load_chunk_etags() -> dict[str, str]:
    try:
        _reject_link(CHUNK_ETAG_FILE.parent)
        _reject_link(CHUNK_ETAG_FILE)
        content = await ayafileio.read_text(CHUNK_ETAG_FILE, encoding="utf-8")
        raw = _CHUNK_ETAGS_ADAPTER.validate_json(content, strict=True)
        return {k: v for k, v in raw.items() if _valid_header_value(v)}
    except FileNotFoundError:
        return {}
    except OSError, UnicodeError, ValidationError, _UnsafeChunkPath:
        logger.opt(exception=True).warning(
            "Failed to load JS chunk ETag cache; cache_file={!s}; downloading chunks without cached ETags",
            CHUNK_ETAG_FILE,
        )
        return {}


async def save_chunk_etags(etags: dict[str, str]) -> None:
    try:
        _reject_link(CHUNK_ETAG_FILE.parent)
        _reject_link(CHUNK_ETAG_FILE)
        await anyio.to_thread.run_sync(write_document, CHUNK_ETAG_FILE, etags)
    except Exception:
        logger.opt(exception=True).warning(
            "Failed to save JS chunk ETag cache; cache_file={!s}; keeping the download outcome unchanged",
            CHUNK_ETAG_FILE,
        )


class Chunks:
    def __init__(self, root: Path) -> None:
        self.root = root.absolute()
        self._cached: dict[str, str] = {}

    def read(self, chunk_path: str) -> str:
        if chunk_path in self._cached:
            return self._cached[chunk_path]

        file = self.path(chunk_path)
        content = file.read_text(encoding="utf-8")
        self._cached[chunk_path] = content
        return content

    def match(self, pattern: re.Pattern[str]) -> tuple[str, re.Match[str]] | None:
        for file in iter_chunk_files(self.root):
            chunk_path = file.relative_to(self.root).as_posix()
            content = self.read(chunk_path)
            if match := pattern.search(content):
                return chunk_path, match
        return None

    def path(self, chunk_path: str) -> Path:
        return _chunk_path(self.root, chunk_path)

    def url(self, chunk_path: str) -> str:
        return f"https://wplace.live/_app/immutable/{chunk_path}"


CHUNK_DISCOVERY_SCRIPT = r"""(async () => {
    const immutablePrefix = "/_app/immutable/";
    const dependencyPattern = /(?:\.\.\/|\.\/)(?:chunks|nodes|entry)\/[A-Za-z0-9._-]+\.js/g;
    const scripts = new Set();
    const pendingNodes = [];
    const visitedNodes = new Set();

    const normalize = url => {
        const parsed = new URL(url, location.href);
        if (parsed.origin !== location.origin || !parsed.pathname.startsWith(immutablePrefix)) {
            return null;
        }
        const path = parsed.pathname.slice(immutablePrefix.length);
        return /^(?:chunks|nodes|entry)\/[A-Za-z0-9_-][A-Za-z0-9._-]*\.js$/.test(path) ? path : null;
    };

    const addScript = url => {
        const path = normalize(url);
        if (path === null || scripts.has(path)) {
            return;
        }
        scripts.add(path);
        if (path.startsWith("nodes/") && !visitedNodes.has(path)) {
            pendingNodes.push(path);
        }
    };

    for (const link of document.querySelectorAll('head link[rel="modulepreload"]')) {
        addScript(link.href);
    }

    while (pendingNodes.length > 0) {
        const nodePath = pendingNodes.shift();
        if (visitedNodes.has(nodePath)) {
            continue;
        }
        visitedNodes.add(nodePath);

        const nodeUrl = new URL(immutablePrefix + nodePath, location.origin);
        try {
            const response = await fetch(nodeUrl, {credentials: "same-origin"});
            if (!response.ok) {
                return {
                    chunk_names: [], resource: nodeUrl.href, status: response.status,
                    retry_after: response.headers.get("Retry-After")
                };
            }
            const source = await response.text();
            for (const match of source.matchAll(dependencyPattern)) {
                addScript(new URL(match[0], nodeUrl).href);
            }
        } catch {
            return {chunk_names: [], resource: nodeUrl.href};
        }
    }

    return {chunk_names: [...scripts]};
})()"""


class ChunkDownloader:
    def __init__(self, max_workers: int) -> None:
        self._client: httpx2.AsyncClient | None = None
        self.max_workers = max_workers
        self.downloaded = 0
        self.etags: dict[str, str] = {}

    @property
    def client(self) -> httpx2.AsyncClient:
        if self._client is None:
            raise RuntimeError("ChunkDownloader client accessed before initialization")
        return self._client

    @classmethod
    async def _extract_chunk_names(cls, page: Page) -> set[str]:
        result = _ChunkDiscoveryResult.model_validate(await page.evaluate(CHUNK_DISCOVERY_SCRIPT))
        if result.resource is not None:
            raise _temporarily_unavailable(result.resource, status=result.status, retry_after=result.retry_after)
        return set(result.chunk_names)

    @classmethod
    async def find_chunk_names(cls) -> set[str]:
        logger.debug("Discovering JS chunks from the browser dependency graph...")
        resource = "https://wplace.live/"
        try:
            async with (
                get_browser(headless=True) as browser,
                await browser.new_context() as context,
                await context.new_page() as page,
            ):
                response = await page.goto(resource, wait_until="domcontentloaded", timeout=60_000)
                if response is None:
                    raise _temporarily_unavailable(resource)
                if not response.ok:
                    raise _temporarily_unavailable(
                        resource, status=response.status, retry_after=response.headers.get("retry-after")
                    )
                await page.wait_for_load_state("load", timeout=60_000)
                await page.wait_for_selector('head link[rel="modulepreload"]', state="attached", timeout=30_000)
                with anyio.fail_after(CHUNK_DISCOVERY_TIMEOUT):
                    chunks = await cls._extract_chunk_names(page)
        except (PlaywrightError, TimeoutError) as exc:
            raise _temporarily_unavailable(resource) from exc

        if not chunks:
            raise ResolveFailed("no JS chunks found in browser dependency graph")

        logger.opt(colors=True).debug(f"Found <y>{len(chunks)}</> JS chunks")
        return chunks

    async def download_chunk(self, chunk_name: str) -> None:
        chunk_path = _chunk_path(CHUNKS_DIR, chunk_name)
        temp_path = chunk_path.with_name(f".{chunk_path.name}.tmp")
        _reject_link(temp_path)
        chunk_path.parent.mkdir(parents=True, exist_ok=True)

        etag_cached = self.etags.get(chunk_name)
        headers = (
            {"If-None-Match": etag_cached}
            if etag_cached
            and _valid_header_value(etag_cached)
            and chunk_path.exists()
            and chunk_path.stat().st_size > 0
            else {}
        )
        url = f"https://wplace.live/_app/immutable/{chunk_name}"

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
            if etag and _valid_header_value(etag):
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
            except _UnsafeChunkPath, ResolveTemporarilyUnavailable:
                raise
            except Exception as exc:
                status = None
                retry_after = None
                if isinstance(exc, httpx2.HTTPStatusError):
                    status = exc.response.status_code
                    retry_after = exc.response.headers.get("retry-after")
                    if retry_after is not None or status in {401, 403, 429}:
                        raise _temporarily_unavailable(chunk_name, status=status, retry_after=retry_after) from exc
                retries += 1
                if retries > MAX_CHUNK_RETRIES:
                    logger.opt(colors=True).exception(
                        f"Failed to download JS chunk: <i><c>{escape_tag(chunk_name)}</></>"
                    )
                    if isinstance(exc, httpx2.RequestError | httpx2.HTTPStatusError):
                        raise _temporarily_unavailable(chunk_name, status=status, retry_after=retry_after) from exc
                    raise
                logger.opt(colors=True).debug(
                    f"Requeuing JS chunk <i><c>{escape_tag(chunk_name)}</></> "
                    f"(retry {retries}/{MAX_CHUNK_RETRIES}): {escape_tag(repr(exc))}"
                )
                heappush(queue, (time.monotonic() + CHUNK_RETRY_DELAY, chunk_name, retries))

    async def prepare_chunks(self, chunk_names: set[str]) -> Chunks:
        _reject_link(CHUNKS_DIR)
        CHUNKS_DIR.mkdir(parents=True, exist_ok=True)
        self.etags = await load_chunk_etags()
        for chunk_name in self.etags.keys() - chunk_names:
            del self.etags[chunk_name]
        for chunk_path in iter_chunk_files(CHUNKS_DIR):
            if chunk_path.relative_to(CHUNKS_DIR).as_posix() not in chunk_names:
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
                await save_chunk_etags(self.etags)

        logger.opt(colors=True).debug(
            f"Prepared JS chunks, <y>{self.downloaded}</> downloaded, <y>{len(chunk_names) - self.downloaded}</> cached"
        )
        return Chunks(CHUNKS_DIR)

    @classmethod
    async def download(cls) -> Chunks:
        chunk_names = await cls.find_chunk_names()
        max_workers = max(4, min(64, (len(chunk_names) + 7) // 8))
        logger.opt(colors=True).debug(
            f"Downloading <y>{len(chunk_names)}</> JS chunks with <y>{max_workers}</> workers"
        )
        return await cls(max_workers=max_workers).prepare_chunks(chunk_names)


PATTERN_PAINT_FN = re.compile(r"await\s+(?P<name>[a-zA-Z0-9_$]+)\.paint\s*\(")


def find_paint_fn(chunks: Chunks) -> ModuleReference:
    found = chunks.match(PATTERN_PAINT_FN)
    if found is None:
        raise ResolveFailed("paint function object not found")
    chunk_path, match = found
    obj_name = match.group("name")

    pattern = (
        r"import\s*\{[^}]*?\b(?P<source>[a-zA-Z0-9_$]+)\s+as\s+"
        + re.escape(obj_name)
        + r"[^}]*?\}\s*from\s*[\"'](?P<chunk>[^\"']+)[\"'];"
    )
    match = re.search(pattern, chunks.read(chunk_path))
    if match is None:
        raise ResolveFailed("import source for paint function object not found")

    source_name = match.group("source")
    source_chunk = match.group("chunk")
    # This is a module URL, not a local filesystem lookup.
    source_chunk_path = posixpath.normpath(posixpath.join(posixpath.dirname(chunk_path), source_chunk))
    chunks.path(source_chunk_path)

    return ModuleReference(export_name=source_name, module_path=chunks.url(source_chunk_path))


PATTERN_WORKER_FN = re.compile(
    r"(?:async\s+)?function\s+(?P<name>[a-zA-Z0-9_$]+)\((?P<arg>[a-zA-Z0-9_$]+)\)\s*\{\s*"
    r"(?:return|await)\s+[a-zA-Z0-9_$]+\(\{\s*type:\s*(?P<quote>['\"`])paintPixels(?P=quote),"
    r"\s*data:\s*(?P=arg)\s*\}\)"
)
PATTERN_EXPORT_BLOCK = re.compile(r"export\s*\{(?P<entries>[^}]*)\};")
PATTERN_EXPORT_ENTRY = re.compile(r"(?P<local>[a-zA-Z0-9_$]+)(?:\s+as\s+(?P<exported>[a-zA-Z0-9_$]+))?")


def _find_exported_name(content: str, local_name: str) -> str | None:
    for block_match in PATTERN_EXPORT_BLOCK.finditer(content):
        for entry in block_match.group("entries").split(","):
            entry_match = PATTERN_EXPORT_ENTRY.fullmatch(entry.strip())
            if entry_match is not None and entry_match.group("local") == local_name:
                return entry_match.group("exported") or local_name
    return None


def find_worker_fn(chunks: Chunks) -> ModuleReference:
    found = chunks.match(PATTERN_WORKER_FN)
    if found is None:
        raise ResolveFailed("service worker wrapper not found")
    chunk_path, match = found
    wrapper_name = match.group("name")

    export_name = _find_exported_name(chunks.read(chunk_path), wrapper_name)
    if export_name is None:
        raise ResolveFailed("exported name for wrapper not found")

    return ModuleReference(export_name=export_name, module_path=chunks.url(chunk_path))


PATTERN_SEASON_NUM_ASSIGN = re.compile(r",(?P<name>[a-zA-Z0-9_$]+)=[a-zA-Z0-9_$]+.seasons.length-1")


def find_season_num(chunks: Chunks) -> ModuleReference:
    found = chunks.match(PATTERN_SEASON_NUM_ASSIGN)
    if found is None:
        raise ResolveFailed("season number assignment not found")
    chunk_path, match = found
    obj_name = match.group("name")

    export_name = _find_exported_name(chunks.read(chunk_path), obj_name)
    if export_name is None:
        raise ResolveFailed("exported name for season number not found")

    return ModuleReference(export_name=export_name, module_path=chunks.url(chunk_path))


JS_STRING = r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`"""
OBJECT_ASSIGN_OBJECT = re.compile(
    rf"(?:{JS_STRING})|//[^\r\n]*|/\*.*?\*/|(?P<object>\bObject\s*\.\s*assign\s*\(\s*\{{)",
    re.DOTALL,
)
OBJECT_STRING_KEY = re.compile(r"(?P<quote>['\"`])(?P<key>(?:\\.|(?!(?P=quote))[^\\\r\n])*)(?P=quote)\s*:")
PATCH_VERSION_FILENAME = re.compile(r"(?P<version>[0-9]+\.[0-9]+\.[0-9]+)(?: - .+)?\.md\Z")


def _object_entries(content: str, opening_brace: int) -> list[str] | None:
    entries: list[str] = []
    entry_start = opening_brace + 1
    brace_depth = 1
    bracket_depth = 0
    parenthesis_depth = 0
    quote: str | None = None
    index = entry_start

    while index < len(content):
        char = content[index]
        if quote is not None:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = None
        elif content.startswith("//", index):
            newline = content.find("\n", index + 2)
            index = len(content) if newline == -1 else newline + 1
            continue
        elif content.startswith("/*", index):
            closing = content.find("*/", index + 2)
            if closing == -1:
                return None
            index = closing + 2
            continue
        elif char in "'\"`":
            quote = char
        elif char == "{":
            brace_depth += 1
        elif char == "}":
            brace_depth -= 1
            if brace_depth == 0:
                entries.append(content[entry_start:index])
                return entries
        elif char == "[":
            bracket_depth += 1
        elif char == "]":
            bracket_depth -= 1
        elif char == "(":
            parenthesis_depth += 1
        elif char == ")":
            parenthesis_depth -= 1
        elif char == "," and brace_depth == 1 and bracket_depth == 0 and parenthesis_depth == 0:
            entries.append(content[entry_start:index])
            entry_start = index + 1
        index += 1

    return None


def find_patch_version(chunks: Chunks) -> str:
    versions: list[tuple[tuple[int, int, int], str]] = []

    for file in iter_chunk_files(chunks.root):
        chunk_path = file.relative_to(chunks.root).as_posix()
        content = chunks.read(chunk_path)
        for match in OBJECT_ASSIGN_OBJECT.finditer(content):
            if match.group("object") is None:
                continue
            entries = _object_entries(content, match.end() - 1)
            if entries is None:
                continue
            for entry in entries:
                key_match = OBJECT_STRING_KEY.match(entry.lstrip())
                if key_match is None:
                    continue
                key = key_match.group("key")
                if not key.startswith("./markdown/"):
                    continue
                filename_match = PATCH_VERSION_FILENAME.fullmatch(key.rsplit("/", 1)[-1])
                if filename_match is None:
                    continue
                version = filename_match.group("version")
                major, minor, patch = map(int, version.split("."))
                versions.append(((major, minor, patch), version))

    if not versions:
        raise ResolveFailed("patch version source not found")
    return max(versions, key=lambda item: item[0])[1]


_resolve_cache: tuple[float, ResolvedJs] | None = None
_resolve_cooldown: _ResolveCooldown | None = None


@with_semaphore(1)
async def resolve_js() -> ResolvedJs:
    global _resolve_cache, _resolve_cooldown
    now = time.monotonic()
    if _resolve_cache is not None and now - _resolve_cache[0] < JS_RESOLUTION_CACHE_TTL:
        logger.debug("Using cached JS resolution")
        return _resolve_cache[1]

    if _resolve_cooldown is not None and now < _resolve_cooldown.retry_at:
        raise ResolveTemporarilyUnavailable(
            _resolve_cooldown.resource,
            retry_at=_resolve_cooldown.retry_at,
            status=_resolve_cooldown.status,
        )

    try:
        chunks = await ChunkDownloader.download()
        result = ResolvedJs(
            modules=ScriptModules(
                painter=find_paint_fn(chunks),
                worker=find_worker_fn(chunks),
                season=find_season_num(chunks),
            ),
            patch_version=find_patch_version(chunks),
        )
    except* ResolveTemporarilyUnavailable as exc_group:
        latest = max(flatten_exception_group(exc_group), key=lambda exc: exc.retry_at)
        _resolve_cooldown = _ResolveCooldown(latest.resource, latest.retry_at, latest.status)
        raise
    _resolve_cooldown = None
    _resolve_cache = (time.monotonic(), result)
    return result
