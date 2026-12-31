from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest

from app.const import assets
from app.exception import ResolveFailed, ResolveTemporarilyUnavailable, flatten_exception_group
from app.wplace.resolver import browser, parse, service
from app.wplace.resolver.cache import Chunks
from app.wplace.resolver.download import ChunkDownloader
from app.wplace.script_data import ModuleReference, ResolvedJs, ScriptModules, SubmitModules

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

    async def discover() -> set[str]:
        async with browser.resolver_page() as active_page:
            return await browser.discover_chunk_names(active_page)

    with pytest.raises(ResolveTemporarilyUnavailable) as exc_info:
        anyio.run(discover)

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
    chunks = make_chunks(
        """
        import {painter as paintObj, state as store} from "./source.js";
        view.getZoom(),store.map=view,ready();
        store.map=null;
        await paintObj.paint([]);
        function wrapper(data){return send({type:"paintPixels",data:data})}
        var ignored=0,seasonNum=state.seasons.length-1;
        export {wrapper as worker, seasonNum as season};
        const patches=Object.assign({"./markdown/1.2.3.md":patch});
        """,
    )
    (chunks.root / "chunks" / "source.js").write_text("export const painter = {paint() {}};", encoding="utf-8")
    return chunks


def _resolve_from_chunks(chunks: Chunks) -> ResolvedJs:
    return ResolvedJs(
        modules=ScriptModules(
            submit=SubmitModules(
                painter=parse.find_paint_fn(chunks),
                worker=parse.find_worker_fn(chunks),
                season=parse.find_season_num(chunks),
            ),
            map_state=parse.find_map_state(chunks),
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
        submit = modules.submit
        assert submit.painter.export_name == "painter"
        assert submit.painter.module_path.endswith("/chunks/source.js")
        assert submit.worker.export_name == "worker"
        assert submit.season.export_name == "season"
        assert submit.worker.module_path == submit.season.module_path == chunks.url("chunks/fixture.js")
        assert modules.map_state.export_name == "state"
        assert modules.map_state.module_path == chunks.url("chunks/source.js")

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


def _sample_modules() -> ScriptModules:
    return ScriptModules(
        submit=SubmitModules(
            painter=ModuleReference(export_name="p", module_path="https://wplace.live/_app/immutable/chunks/p.js"),
            worker=ModuleReference(export_name="w", module_path="https://wplace.live/_app/immutable/chunks/w.js"),
            season=ModuleReference(export_name="s", module_path="https://wplace.live/_app/immutable/chunks/s.js"),
        ),
        map_state=ModuleReference(export_name="m", module_path="https://wplace.live/_app/immutable/chunks/s.js"),
    )


def test_verify_modules_passes_camel_case_payload_and_accepts_empty_failures() -> None:
    calls: list[tuple[str, object]] = []

    async def evaluate(script: str, arg: object) -> object:
        calls.append((script, arg))
        return {"failures": []}

    modules = _sample_modules()
    anyio.run(browser.verify_modules, cast("Any", SimpleNamespace(evaluate=evaluate)), modules)

    assert calls == [
        (
            assets.module_verify(),
            {
                "submit": {
                    "painter": {"exportName": "p", "modulePath": "https://wplace.live/_app/immutable/chunks/p.js"},
                    "worker": {"exportName": "w", "modulePath": "https://wplace.live/_app/immutable/chunks/w.js"},
                    "season": {"exportName": "s", "modulePath": "https://wplace.live/_app/immutable/chunks/s.js"},
                },
                "mapState": {"exportName": "m", "modulePath": "https://wplace.live/_app/immutable/chunks/s.js"},
            },
        )
    ]


@pytest.mark.parametrize(
    ("failures", "expected_fragment"),
    [
        (
            [{"role": "painter", "kind": "export", "module_path": "https://wplace.live/p.js", "detail": "p"}],
            "painter (export): p",
        ),
        (
            [{"role": "worker", "kind": "type", "module_path": "https://wplace.live/w.js", "detail": "object"}],
            "worker (type): object",
        ),
        (
            [
                {"role": "painter", "kind": "import", "module_path": "https://wplace.live/p.js", "detail": "net err"},
                {"role": "season", "kind": "type", "module_path": "https://wplace.live/s.js", "detail": "undefined"},
            ],
            "season (type): undefined",
        ),
    ],
)
def test_verify_modules_raises_resolve_failed_on_contract_mismatch(
    failures: list[dict[str, str]], expected_fragment: str
) -> None:
    async def evaluate(_script: str, _arg: object) -> object:
        return {"failures": failures}

    with pytest.raises(ResolveFailed, match=r"resolved JS module verification failed") as exc_info:
        anyio.run(browser.verify_modules, cast("Any", SimpleNamespace(evaluate=evaluate)), _sample_modules())
    assert expected_fragment in str(exc_info.value)


def test_verify_modules_defers_on_import_failure(resolver_clock: SimpleNamespace) -> None:
    module_path = "https://wplace.live/_app/immutable/chunks/p.js"

    async def evaluate(_script: str, _arg: object) -> object:
        return {
            "failures": [
                {"role": "painter", "kind": "import", "module_path": module_path, "detail": "TypeError: fetch failed"}
            ]
        }

    with pytest.raises(ResolveTemporarilyUnavailable) as exc_info:
        anyio.run(browser.verify_modules, cast("Any", SimpleNamespace(evaluate=evaluate)), _sample_modules())

    assert exc_info.value.resource == module_path
    assert exc_info.value.status is None
    assert exc_info.value.retry_at == resolver_clock.now + 60


@pytest.mark.usefixtures("resolver_clock")
@pytest.mark.parametrize("build_version", ["1700000000123", None])
def test_resolve_js_reuses_discovery_page_for_verification_and_caches(
    monkeypatch: pytest.MonkeyPatch, make_chunks: MakeChunks, build_version: str | None
) -> None:
    chunks = _resolvable_chunks(make_chunks)
    names = ["chunks/fixture.js", "chunks/source.js"]
    if build_version is not None:
        (chunks.root / "nodes").mkdir()
        (chunks.root / "nodes/2.layout.js").write_text(f"render(el, `Version: {build_version}`);", encoding="utf-8")
        names.append("nodes/2.layout.js")
    browser_opens = 0
    scripts_run: list[str] = []

    async def goto(_url: str, **_kwargs: object) -> Any:
        return SimpleNamespace(ok=True)

    async def ready(*_args: object, **_kwargs: object) -> None:
        pass

    async def evaluate(script: str, arg: object = None) -> object:
        scripts_run.append(script)
        if arg is None:
            return {"chunk_names": names}
        return {"failures": []}

    page = SimpleNamespace(goto=goto, wait_for_load_state=ready, wait_for_selector=ready, evaluate=evaluate)
    closed = _mock_discovery_browser(monkeypatch, page)
    original_get_browser = browser.get_browser

    def counting_get_browser(**kwargs: Any) -> Any:
        nonlocal browser_opens
        browser_opens += 1
        return original_get_browser(**kwargs)

    monkeypatch.setattr(browser, "get_browser", counting_get_browser)

    async def prepare_chunks(_self: ChunkDownloader, _names: set[str]) -> Chunks:
        return chunks

    monkeypatch.setattr(ChunkDownloader, "prepare_chunks", prepare_chunks)

    async def run() -> None:
        first = await service.resolve_js()
        second = await service.resolve_js()
        assert first == second
        assert first.patch_version == "1.2.3"
        assert first.build_version == build_version

    anyio.run(run)

    assert browser_opens == 1
    assert scripts_run == [assets.chunk_discovery(), assets.module_verify()]
    assert page in closed


@pytest.mark.parametrize("failure_mode", ["download_timeout", "verify_contract", "verify_timeout"])
def test_resolve_js_handles_post_discovery_failures_without_misattribution(
    monkeypatch: pytest.MonkeyPatch, make_chunks: MakeChunks, resolver_clock: SimpleNamespace, failure_mode: str
) -> None:
    chunks = _resolvable_chunks(make_chunks)
    if failure_mode == "verify_timeout":
        monkeypatch.setattr(browser, "MODULE_VERIFY_TIMEOUT", 0)
    attempts = 0

    async def goto(_url: str, **_kwargs: object) -> Any:
        return SimpleNamespace(ok=True)

    async def ready(*_args: object, **_kwargs: object) -> None:
        pass

    async def evaluate(_script: str, arg: object = None) -> object:
        nonlocal attempts
        if arg is None:
            attempts += 1
            return {"chunk_names": ["chunks/fixture.js", "chunks/source.js"]}
        if failure_mode == "verify_timeout":
            await anyio.Event().wait()
        return {
            "failures": [{"role": "worker", "kind": "type", "module_path": "https://wplace.live/w.js", "detail": "num"}]
        }

    page = SimpleNamespace(goto=goto, wait_for_load_state=ready, wait_for_selector=ready, evaluate=evaluate)
    closed = _mock_discovery_browser(monkeypatch, page)

    async def prepare_chunks(_self: ChunkDownloader, _names: set[str]) -> Chunks:
        if failure_mode == "download_timeout":
            raise TimeoutError("download stalled")
        return chunks

    monkeypatch.setattr(ChunkDownloader, "prepare_chunks", prepare_chunks)

    async def run() -> None:
        if failure_mode == "download_timeout":
            with pytest.raises(TimeoutError, match="download stalled"):
                await service.resolve_js()
            assert page in closed
            assert service._state.resolved is None
            assert service._state.cooldown is None
        elif failure_mode == "verify_contract":
            with pytest.raises(ResolveFailed, match="worker \\(type\\): num"):
                await service.resolve_js()
            assert page in closed
            assert service._state.resolved is None
            assert service._state.cooldown is None
            # Contract failure does not enter cooldown, so a second attempt runs discovery again.
            with pytest.raises(ResolveFailed):
                await service.resolve_js()
            assert attempts == 2
        else:
            with pytest.raises(ExceptionGroup) as exc_info:
                await service.resolve_js()
            (error,) = flatten_exception_group(exc_info.value)
            assert isinstance(error, ResolveTemporarilyUnavailable)
            assert isinstance(error.__cause__, TimeoutError)
            assert error.resource == "https://wplace.live/"
            assert error.retry_at == resolver_clock.now + 60
            assert page in closed
            assert service._state.resolved is None
            with pytest.raises(ResolveTemporarilyUnavailable) as cooldown_info:
                await service.resolve_js()
            assert cooldown_info.value.retry_at == error.retry_at
            assert attempts == 1

    anyio.run(run)
