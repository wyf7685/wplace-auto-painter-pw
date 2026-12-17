from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest

from app.exception import ResolveTemporarilyUnavailable
from app.utils import flatten_exception_group
from app.wplace.resolver import browser, parse, service
from app.wplace.resolver.cache import Chunks
from app.wplace.script_data import ResolvedJs, ScriptModules

type MakeChunks = Callable[[str], Chunks]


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

    monkeypatch.setattr(browser, "get_browser", lambda **_kwargs: managed(SimpleNamespace(new_context=new_context)))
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
            raise browser.PlaywrightError("navigation failed")
        return SimpleNamespace(ok=stage == "dependency", status=429, headers={"retry-after": "120"})

    async def ready(*_args: object, **_kwargs: object) -> None:
        pass

    async def evaluate(_script: str) -> object:
        return {"chunk_names": [], "resource": resource, "status": 429, "retry_after": "120"}

    page = SimpleNamespace(goto=goto, wait_for_load_state=ready, wait_for_selector=ready, evaluate=evaluate)
    closed = _mock_discovery_browser(monkeypatch, page)
    with pytest.raises(ResolveTemporarilyUnavailable) as exc_info:
        anyio.run(browser.find_chunk_names)

    assert page in closed
    assert exc_info.value.resource == resource
    assert exc_info.value.status == (None if stage == "navigation" else 429)
    assert exc_info.value.retry_at == resolver_clock.now + (60 if stage == "navigation" else 120)
    if stage == "navigation":
        assert isinstance(exc_info.value.__cause__, browser.PlaywrightError)


def test_discovery_timeout_closes_page_and_enters_shared_cooldown(
    monkeypatch: pytest.MonkeyPatch, resolver_clock: SimpleNamespace
) -> None:
    monkeypatch.setattr(browser, "CHUNK_DISCOVERY_TIMEOUT", 0)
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
                await service.resolve_js()

            (error,) = flatten_exception_group(exc_info.value)
            assert isinstance(error, ResolveTemporarilyUnavailable)
            assert isinstance(error.__cause__, TimeoutError)
            assert error.resource == "https://wplace.live/"
            assert error.retry_at == resolver_clock.now + 60
            assert page in closed

            with pytest.raises(ResolveTemporarilyUnavailable) as cooldown_info:
                await service.resolve_js()
            assert cooldown_info.value.retry_at == error.retry_at
            assert evaluations == 1

    anyio.run(run)


def _resolvable_chunks(make_chunks: MakeChunks) -> Chunks:
    return make_chunks(
        """
        import {painter as paintObj} from "./source.js";
        await paintObj.paint([]);
        function wrapper(data){return send({type:"paintPixels",data:data})}
        var ignored=0,seasonNum=state.seasons.length-1;
        export {wrapper as worker, seasonNum as season};
        const patches=Object.assign({"./markdown/1.2.3.md":patch});
        """,
    )


def _resolve_from_chunks(chunks: Chunks) -> ResolvedJs:
    return ResolvedJs(
        modules=ScriptModules(
            painter=parse.find_paint_fn(chunks),
            worker=parse.find_worker_fn(chunks),
            season=parse.find_season_num(chunks),
        ),
        patch_version=parse.find_patch_version(chunks),
    )


def test_resolver_shares_cooldown_then_refreshes_once_for_concurrent_users(
    monkeypatch: pytest.MonkeyPatch, make_chunks: MakeChunks, resolver_clock: SimpleNamespace
) -> None:
    chunks = _resolvable_chunks(make_chunks)
    calls = 0

    async def run() -> None:
        refresh_started = anyio.Event()
        release_refresh = anyio.Event()

        async def fetch() -> ResolvedJs:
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
            return _resolve_from_chunks(chunks)

        monkeypatch.setattr(service, "_fetch_resolved_js", fetch)
        with pytest.raises(ExceptionGroup):
            await service.resolve_js()

        resolver_clock.now = 219
        with pytest.raises(ResolveTemporarilyUnavailable) as exc_info:
            await service.resolve_js()
        assert exc_info.value.retry_at == 220
        assert exc_info.value.resource == "chunks/b.js"
        assert calls == 1

        resolver_clock.now = 220
        results: list[ResolvedJs] = []

        async def resolve_for_user() -> None:
            results.append(await service.resolve_js())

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
def test_cancelled_resolution_does_not_create_shared_backoff(
    monkeypatch: pytest.MonkeyPatch, make_chunks: MakeChunks
) -> None:
    chunks = _resolvable_chunks(make_chunks)
    calls = 0

    async def run() -> None:
        async def fetch() -> ResolvedJs:
            nonlocal calls
            calls += 1
            if calls == 1:
                scope.cancel()
                await anyio.lowlevel.checkpoint()
            return _resolve_from_chunks(chunks)

        monkeypatch.setattr(service, "_fetch_resolved_js", fetch)
        with anyio.CancelScope() as scope:
            await service.resolve_js()
        assert scope.cancelled_caught
        assert (await service.resolve_js()).patch_version == "1.2.3"
        assert calls == 2

    anyio.run(run)
