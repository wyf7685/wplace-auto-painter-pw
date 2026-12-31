import time
from dataclasses import dataclass

from app.exception import flatten_exception_group
from app.utils import with_semaphore
lazy from app.exception import ResolveTemporarilyUnavailable
lazy from app.log import logger

from . import cache
from .backoff import ResolveCooldown
from .browser import discover_chunk_names, resolver_page, verify_modules
from .download import ChunkDownloader
from .parse import (
    find_build_version,
    find_map_state,
    find_paint_fn,
    find_patch_version,
    find_season_num,
    find_worker_fn,
)
lazy from ..script_data import ResolvedJs, ScriptModules, SubmitModules

# Chunk URLs are content-hashed; avoid browser startup on every painting cycle.
JS_RESOLUTION_CACHE_TTL = 60 * 60


@dataclass(slots=True)
class ResolverState:
    resolved: tuple[float, ResolvedJs] | None = None
    cooldown: ResolveCooldown | None = None


_state = ResolverState()


async def _fetch_resolved_js() -> ResolvedJs:
    async with resolver_page() as page:
        chunk_names = await discover_chunk_names(page)
        downloader = ChunkDownloader.for_chunks(cache.CHUNKS_DIR, cache.CHUNK_ETAG_FILE, chunk_names)
        chunks = await downloader.prepare_chunks(chunk_names)
        build_version = find_build_version(chunks, chunk_names)
        logger.debug("WPlace build version: {}", build_version or "unknown")
        modules = ScriptModules(
            submit=SubmitModules(
                painter=find_paint_fn(chunks),
                worker=find_worker_fn(chunks),
                season=find_season_num(chunks),
            ),
            map_state=find_map_state(chunks),
        )
        patch_version = find_patch_version(chunks)
        await verify_modules(page, modules)
        return ResolvedJs(modules=modules, patch_version=patch_version, build_version=build_version)


@with_semaphore(1)
async def resolve_js() -> ResolvedJs:
    now = time.monotonic()
    if _state.resolved is not None and now - _state.resolved[0] < JS_RESOLUTION_CACHE_TTL:
        logger.debug("Using cached JS resolution")
        return _state.resolved[1]

    if _state.cooldown is not None and now < _state.cooldown.retry_at:
        raise _state.cooldown.error()

    try:
        result = await _fetch_resolved_js()
    except* ResolveTemporarilyUnavailable as exc_group:
        latest = max(flatten_exception_group(exc_group), key=lambda exc: exc.retry_at)
        _state.cooldown = ResolveCooldown(latest.resource, latest.retry_at, latest.status)
        raise
    _state.cooldown = None
    _state.resolved = (time.monotonic(), result)
    return result
