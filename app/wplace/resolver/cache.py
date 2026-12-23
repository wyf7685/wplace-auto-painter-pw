import re
from collections.abc import Iterator
from pathlib import Path

from pydantic import ConfigDict, TypeAdapter, ValidationError
lazy import anyio.to_thread
lazy import ayafileio

from app.const import DATA_DIR
from app.exception import ResolveFailed
lazy from app.config import write_document
lazy from app.log import logger

# Computed at import time: the resolver probe redirects `DATA_DIR` before importing this package.
CHUNKS_DIR = DATA_DIR / "js_chunks"
CHUNK_ETAG_FILE = CHUNKS_DIR / "etag.json"
IMMUTABLE_BASE_URL = "https://wplace.live/_app/immutable/"

_CHUNK_ETAGS_ADAPTER = TypeAdapter(dict[str, str], config=ConfigDict(hide_input_in_errors=True))
_SAFE_CHUNK_NAME_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*/[A-Za-z0-9_-][A-Za-z0-9._-]*\.js\Z")
_WINDOWS_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)


class UnsafeChunkPath(ResolveFailed):
    """An unsafe local path cannot be repaired by retrying the download."""


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def reject_link(path: Path) -> None:
    if _linked(path):
        raise UnsafeChunkPath(f"Refusing linked JS cache path: {path}")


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


def safe_chunk_path(root: Path, name: str) -> Path:
    directory, _, filename = name.partition("/")
    stem = filename.removesuffix(".js").split(".", 1)[0].lower()
    if (
        _SAFE_CHUNK_NAME_RE.fullmatch(name) is None
        or ".." in name
        or directory.split(".", 1)[0].lower() in _WINDOWS_RESERVED_STEMS
        or stem in _WINDOWS_RESERVED_STEMS
    ):
        raise UnsafeChunkPath(f"Invalid JS chunk path: {name}")
    path = root / name
    reject_link(root)
    reject_link(path.parent)
    reject_link(path)
    return path


def valid_header_value(value: str) -> bool:
    return bool(value) and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


async def load_chunk_etags(etag_file: Path) -> dict[str, str]:
    try:
        reject_link(etag_file.parent)
        reject_link(etag_file)
        content = await ayafileio.read_text(etag_file, encoding="utf-8")
        raw = _CHUNK_ETAGS_ADAPTER.validate_json(content, strict=True)
        return {k: v for k, v in raw.items() if valid_header_value(v)}
    except FileNotFoundError:
        return {}
    except OSError, UnicodeError, ValidationError, UnsafeChunkPath:
        logger.opt(exception=True).warning(
            "Failed to load JS chunk ETag cache; cache_file={!s}; downloading chunks without cached ETags",
            etag_file,
        )
        return {}


async def save_chunk_etags(etag_file: Path, etags: dict[str, str]) -> None:
    try:
        reject_link(etag_file.parent)
        reject_link(etag_file)
        await anyio.to_thread.run_sync(write_document, etag_file, dict(sorted(etags.items())))
    except Exception:
        logger.opt(exception=True).warning(
            "Failed to save JS chunk ETag cache; cache_file={!s}; keeping the download outcome unchanged",
            etag_file,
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

    def iter_contents(self) -> Iterator[tuple[str, str]]:
        for file in iter_chunk_files(self.root):
            chunk_path = file.relative_to(self.root).as_posix()
            yield chunk_path, self.read(chunk_path)

    def match(self, pattern: re.Pattern[str]) -> tuple[str, re.Match[str]] | None:
        for chunk_path, content in self.iter_contents():
            if match := pattern.search(content):
                return chunk_path, match
        return None

    def path(self, chunk_path: str) -> Path:
        return safe_chunk_path(self.root, chunk_path)

    def url(self, chunk_path: str) -> str:
        return f"{IMMUTABLE_BASE_URL}{chunk_path}"
