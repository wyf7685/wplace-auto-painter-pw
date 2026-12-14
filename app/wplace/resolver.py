import json
import re
from dataclasses import dataclass
lazy import math
lazy import posixpath
lazy import time
lazy from collections.abc import Iterator
lazy from email.utils import parsedate_to_datetime
lazy from heapq import heapify, heappop, heappush
lazy from pathlib import Path

lazy import anyio
lazy import ayafileio
lazy import httpx2
lazy from playwright.async_api import Error as PlaywrightError

from app.const import DATA_DIR
from app.exception import ResolveFailed, ResolveTemporarilyUnavailable
from app.utils import flatten_exception_group, with_semaphore
lazy from app.browser import get_browser
lazy from app.config import GlobalConfig
lazy from app.log import escape_tag, logger

CHUNKS_DIR, CHUNK_ETAG_FILE = DATA_DIR / "js_chunks", DATA_DIR / "js_chunks" / "etag.json"
CHUNK_DISCOVERY_TIMEOUT, RESOLVE_RETRY_DELAY, CHUNK_RETRY_DELAY, MAX_CHUNK_BYTES = 30, 60, 1, 16 * 1024 * 1024
_SAFE_CHUNK_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*/[A-Za-z0-9_-][A-Za-z0-9._-]*\.js\Z")
_HDR_OK = re.compile(r"[^\x00-\x1f\x7f]+")
_WIN_STEMS = frozenset({"con", "prn", "aux", "nul", *(f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10))})


@dataclass(frozen=True, slots=True)
class ResolvedJs:
    modules: tuple[tuple[str, str], tuple[str, str], tuple[str, str]]
    patch_version: str


def _retry_at(retry_after: str | None) -> float:
    delay = float(RESOLVE_RETRY_DELAY)
    if retry_after is not None and (val := retry_after.strip()):
        try:
            if re.fullmatch(r"[0-9]+", val):
                delay = float(val)
            elif (dt := parsedate_to_datetime(val)).tzinfo is not None:
                delay = dt.timestamp() - time.time()
        except ValueError, OverflowError:
            pass
    return time.monotonic() + max(CHUNK_RETRY_DELAY, delay if math.isfinite(delay) else float(RESOLVE_RETRY_DELAY))


def _unavail(res: str, *, status: int | None = None, retry_after: str | None = None) -> ResolveTemporarilyUnavailable:
    return ResolveTemporarilyUnavailable(res, retry_at=_retry_at(retry_after), status=status)


def _reject_links(*paths: Path) -> None:
    for path in paths:
        if path.is_symlink() or path.is_junction():
            raise ResolveFailed(f"Refusing linked JS cache path: {path}")


def iter_chunk_files(root: Path) -> Iterator[Path]:
    if not (root.is_symlink() or root.is_junction()) and root.is_dir():
        for d in (x for x in root.iterdir() if not x.is_symlink() and not x.is_junction() and x.is_dir()):
            yield from (p for p in d.glob("*.js") if not p.is_symlink() and not p.is_junction() and p.is_file())


def _chunk_path(root: Path, name: str) -> Path:
    d, _, fn = name.partition("/")
    stems = (d.split(".", 1)[0].lower(), fn.removesuffix(".js").split(".", 1)[0].lower())
    if not _SAFE_CHUNK_RE.fullmatch(name) or ".." in name or any(s in _WIN_STEMS for s in stems):
        raise ResolveFailed(f"Invalid JS chunk path: {name}")
    _reject_links(root, (path := root / name).parent, path)
    return path


async def load_chunk_etags() -> dict[str, str]:
    try:
        _reject_links(CHUNK_ETAG_FILE.parent, CHUNK_ETAG_FILE)
        raw = json.loads(await ayafileio.read_text(CHUNK_ETAG_FILE, encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, ResolveFailed) as exc:
        if not isinstance(exc, FileNotFoundError):
            logger.opt(exception=True).warning("Failed to load JS chunk ETag cache; file={!s}", CHUNK_ETAG_FILE)
        return {}
    if isinstance(raw, dict) and all(type(k) is str and type(v) is str for k, v in raw.items()):
        return {k: v for k, v in raw.items() if _HDR_OK.fullmatch(v)}
    logger.warning("Invalid JS chunk ETag mapping; file={!s}", CHUNK_ETAG_FILE)
    return {}


async def save_chunk_etags(etags: dict[str, str]) -> None:
    tmp = CHUNK_ETAG_FILE.with_name(f".{CHUNK_ETAG_FILE.name}.tmp")
    try:
        _reject_links(CHUNK_ETAG_FILE.parent, CHUNK_ETAG_FILE, tmp)
        await ayafileio.write_text(tmp, json.dumps(etags, indent=2), encoding="utf-8")
        _reject_links(CHUNK_ETAG_FILE)
        tmp.replace(CHUNK_ETAG_FILE)
    except Exception:
        tmp.unlink(missing_ok=True)
        logger.opt(exception=True).warning("Failed to save JS chunk ETag cache; file={!s}", CHUNK_ETAG_FILE)


class Chunks:
    def __init__(self, root: Path) -> None:
        self.root, self._cached = root.absolute(), {}

    def read(self, chunk_path: str) -> str:
        if chunk_path not in self._cached:
            self._cached[chunk_path] = _chunk_path(self.root, chunk_path).read_text(encoding="utf-8")
        return self._cached[chunk_path]

    def match(self, pat: re.Pattern[str]) -> tuple[str, re.Match[str]] | None:
        for file in iter_chunk_files(self.root):
            if m := pat.search(self.read(rel := file.relative_to(self.root).as_posix())):
                return rel, m
        return None


CHUNK_DISCOVERY_SCRIPT = r"""(async()=>{const p="/_app/immutable/",s=new Set(),q=[],add=u=>{const x=new URL(u,
location.href);if(x.origin!==location.origin||!x.pathname.startsWith(p))return;const k=x.pathname.slice(p.length);if(
!/^(?:chunks|nodes|entry)\/[\w-][\w.-]*\.js$/.test(k)||s.has(k))return;s.add(k);if(k.startsWith("nodes/"))q.push(k);};
for(const e of document.querySelectorAll('head link[rel="modulepreload"]'))add(e.href);while(q.length){const u=new URL(
p+q.shift(),location.origin);try{const r=await fetch(u,{credentials:"same-origin"});if(!r.ok)return{chunk_names:[],
resource:u.href,status:r.status,retry_after:r.headers.get("Retry-After")};for(const m of(await r.text()).matchAll(
/\.\.?\/(?:chunks|nodes|entry)\/[\w.-]+\.js/g))add(new URL(m[0],u).href);}catch{return{chunk_names:[],resource:u.href};
}}return{chunk_names:[...s]};})()"""


class ChunkDownloader:
    _client: httpx2.AsyncClient | None = None

    def __init__(self, max_workers: int) -> None:
        self.max_workers, self.etags = max_workers, {}

    @classmethod
    async def find_chunk_names(cls) -> set[str]:
        url = "https://wplace.live/"
        try:
            async with get_browser(headless=True) as b, await b.new_context() as ctx, await ctx.new_page() as page:
                if (resp := await page.goto(url, wait_until="domcontentloaded", timeout=60_000)) is None or not resp.ok:
                    st, ra = (resp.status, resp.headers.get("retry-after")) if resp else (None, None)
                    raise _unavail(url, status=st, retry_after=ra)
                await page.wait_for_load_state("load", timeout=60_000)
                await page.wait_for_selector('head link[rel="modulepreload"]', state="attached", timeout=30_000)
                with anyio.fail_after(CHUNK_DISCOVERY_TIMEOUT):
                    raw = await page.evaluate(CHUNK_DISCOVERY_SCRIPT)
        except (PlaywrightError, TimeoutError) as exc:
            raise _unavail(url) from exc
        ns = raw.get("chunk_names") if isinstance(raw, dict) else None
        if not isinstance(raw, dict) or not isinstance(ns, list) or any(type(x) is not str for x in ns):
            raise ResolveFailed("Invalid JS chunk discovery payload")
        if (res := raw.get("resource")) is not None:
            s, r = raw.get("status"), raw.get("retry_after")
            raise _unavail(str(res), status=s if type(s) is int else None, retry_after=r if type(r) is str else None)
        if not (chunks := set(ns)) or len(chunks) > 512:
            raise ResolveFailed("Invalid discovered JS chunk count")
        return chunks

    async def download_chunk(self, name: str) -> None:
        _reject_links(tmp := (path := _chunk_path(CHUNKS_DIR, name)).with_name(f".{path.name}.tmp"))
        path.parent.mkdir(parents=True, exist_ok=True)
        assert self._client is not None
        c = self.etags.get(name)
        hdrs = {"If-None-Match": c} if c and _HDR_OK.fullmatch(c) and path.exists() and path.stat().st_size > 0 else {}
        try:
            async with self._client.stream("GET", f"https://wplace.live/_app/immutable/{name}", headers=hdrs) as resp:
                if resp.status_code == 304:
                    return
                resp.raise_for_status()
                written = 0
                async with ayafileio.open(tmp, "wb") as f:
                    async for chunk in resp.aiter_bytes(1024 * 1024):
                        if (written := written + len(chunk)) > MAX_CHUNK_BYTES:
                            raise ResolveFailed(f"JS chunk exceeds {MAX_CHUNK_BYTES} bytes: {name}")
                        await f.write(chunk)
            tmp.replace(path)
            self.etags.pop(name, None)
            if (etag := resp.headers.get("ETag")) and _HDR_OK.fullmatch(etag):
                self.etags[name] = etag
        finally:
            tmp.unlink(missing_ok=True)

    async def download_worker(self, queue: list[tuple[float, str, int]]) -> None:
        while queue:
            ready_at, name, retries = heappop(queue)
            if (delay := ready_at - time.monotonic()) > 0:
                await anyio.sleep(delay)
            try:
                await self.download_chunk(name)
            except ResolveFailed, ResolveTemporarilyUnavailable:
                raise
            except Exception as exc:
                h = exc.response if isinstance(exc, httpx2.HTTPStatusError) else None
                st, ra = (h.status_code, h.headers.get("retry-after")) if h else (None, None)
                if ra is not None or st in {401, 403, 429}:
                    raise _unavail(name, status=st, retry_after=ra) from exc
                if (retries := retries + 1) > 3:
                    logger.opt(colors=True).exception(f"Failed to download JS chunk: <i><c>{escape_tag(name)}</></>")
                    if isinstance(exc, httpx2.RequestError) or h is not None:
                        raise _unavail(name, status=st, retry_after=ra) from exc
                    raise
                heappush(queue, (time.monotonic() + CHUNK_RETRY_DELAY, name, retries))

    async def prepare_chunks(self, names: set[str]) -> Chunks:
        _reject_links(CHUNKS_DIR)
        CHUNKS_DIR.mkdir(parents=True, exist_ok=True)
        self.etags = {k: v for k, v in (await load_chunk_etags()).items() if k in names}
        for p in (p for p in iter_chunk_files(CHUNKS_DIR) if p.relative_to(CHUNKS_DIR).as_posix() not in names):
            p.unlink(missing_ok=True)
        heapify(queue := [(0.0, n, 0) for n in names])
        client = httpx2.AsyncClient(proxy=GlobalConfig.load().proxy, timeout=30)
        try:
            async with client as self._client, anyio.create_task_group() as tg:
                for _ in range(self.max_workers):
                    tg.start_soon(self.download_worker, queue)
        finally:
            with anyio.CancelScope(shield=True):
                await save_chunk_etags(self.etags)
        return Chunks(CHUNKS_DIR)

    @classmethod
    async def download(cls) -> Chunks:
        return await cls(max(4, min(64, (len(ns := await cls.find_chunk_names()) + 7) // 8))).prepare_chunks(ns)


_WORKER_RE = re.compile(
    r"(?:async\s+)?function\s+(?P<name>[a-zA-Z0-9_$]+)\((?P<arg>[a-zA-Z0-9_$]+)\)\s*\{\s*"
    r"(?:return|await)\s+[a-zA-Z0-9_$]+\(\{\s*type:\s*(?P<q>['\"`])paintPixels(?P=q),\s*data:\s*(?P=arg)\s*\}\)"
)
_SEASON_RE = re.compile(r",(?P<name>[a-zA-Z0-9_$]+)=[a-zA-Z0-9_$]+.seasons.length-1")
_EXP_BLK_RE = re.compile(r"export\s*\{(?P<entries>[^}]*)\};")
_EXP_ENT_RE = re.compile(r"(?P<local>[a-zA-Z0-9_$]+)(?:\s+as\s+(?P<exported>[a-zA-Z0-9_$]+))?")
_JS_STR = r""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`"""
_ASSIGN_RE = re.compile(rf"(?:{_JS_STR})|//[^\r\n]*|/\*.*?\*/|(?P<obj>\bObject\s*\.\s*assign\s*\(\s*\{{)", re.DOTALL)
_TOK_RE = re.compile(rf"(?:{_JS_STR})|//[^\r\n]*|(?P<uc>/\*)(?!.*?\*/)|/\*.*?\*/|(?P<p>[{{}}\[\](),])", re.DOTALL)
_KEY_RE = re.compile(r"\s*(?P<q>['\"`])\./markdown/(?P<key>(?:\\.|(?!(?P=q))[^\\\r\n])*)(?P=q)\s*:")
_PATCH_RE = re.compile(r"(?P<v>[0-9]+\.[0-9]+\.[0-9]+)(?: - .+)?\.md\Z")


def _find_exported(chunks: Chunks, pat: re.Pattern[str], missing_err: str, exp_err: str) -> tuple[str, str]:
    if (found := chunks.match(pat)) is None:
        raise ResolveFailed(missing_err)
    rel, local = found[0], found[1].group("name")
    for bm in _EXP_BLK_RE.finditer(chunks.read(rel)):
        for entry in bm.group("entries").split(","):
            if (em := _EXP_ENT_RE.fullmatch(entry.strip())) and em.group("local") == local:
                return em.group("exported") or local, f"https://wplace.live/_app/immutable/{rel}"
    raise ResolveFailed(exp_err)


def find_patch_version(chunks: Chunks) -> str:
    versions: list[str] = []
    for s in (chunks.read(f.relative_to(chunks.root).as_posix()) for f in iter_chunk_files(chunks.root)):
        for am in (m for m in _ASSIGN_RE.finditer(s) if m.group("obj") is not None):
            starts, bd, nd = [am.end()], 1, 0
            for tok in _TOK_RE.finditer(s, am.end()):
                if tok.group("uc") is not None:
                    break
                if (p := tok.group("p")) is None:
                    continue
                bd, nd = bd + (p == "{") - (p == "}"), nd + (p in "[(") - (p in "])")
                if p == "," and bd == 1 and nd == 0:
                    starts.append(tok.end())
                elif bd == 0:
                    versions.extend(
                        pm.group(1)
                        for pos in starts
                        if (km := _KEY_RE.match(s, pos)) and (pm := _PATCH_RE.fullmatch(km.group(2).rsplit("/", 1)[-1]))
                    )
                    break
    if not versions:
        raise ResolveFailed("patch version source not found")
    return max(versions, key=lambda v: tuple(map(int, v.split("."))))


_resolve_cache: tuple[float, ResolvedJs] | None = None
_resolve_cooldown: tuple[str, float, int | None] | None = None


@with_semaphore(1)
async def resolve_js() -> ResolvedJs:
    global _resolve_cache, _resolve_cooldown
    now = time.monotonic()
    if _resolve_cache is not None and now - _resolve_cache[0] < 3600:
        return _resolve_cache[1]
    if (cd := _resolve_cooldown) is not None and now < cd[1]:
        raise ResolveTemporarilyUnavailable(cd[0], retry_at=cd[1], status=cd[2])
    try:
        chunks, fe = await ChunkDownloader.download(), _find_exported
        if (found := chunks.match(re.compile(r"await\s+(?P<name>[a-zA-Z0-9_$]+)\.paint\s*\("))) is None:
            raise ResolveFailed("paint function object not found")
        rel, n = found[0], re.escape(found[1].group("name"))
        pat = rf"import\s*\{{[^}}]*?\b(?P<src>[a-zA-Z0-9_$]+)\s+as\s+{n}[^}}]*?\}}\s*from\s*[\"'](?P<ch>[^\"']+)[\"'];"
        if (im := re.search(pat, chunks.read(rel))) is None:
            raise ResolveFailed("import source for paint function object not found")
        _chunk_path(chunks.root, src_rel := posixpath.normpath(posixpath.join(posixpath.dirname(rel), im.group("ch"))))
        mods = (
            (im.group("src"), f"https://wplace.live/_app/immutable/{src_rel}"),
            fe(chunks, _WORKER_RE, "service worker wrapper not found", "exported name for wrapper not found"),
            fe(chunks, _SEASON_RE, "season number assignment not found", "exported name for season number not found"),
        )
        res = ResolvedJs(modules=mods, patch_version=find_patch_version(chunks))
    except* ResolveTemporarilyUnavailable as eg:
        lat = max(flatten_exception_group(eg), key=lambda e: e.retry_at)
        _resolve_cooldown = (lat.resource, lat.retry_at, lat.status)
        raise
    _resolve_cooldown, _resolve_cache = None, (time.monotonic(), res)
    return res
