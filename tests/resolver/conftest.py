from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from app.wplace.resolver import backoff, download, service
from app.wplace.resolver.cache import Chunks

type MakeChunks = Callable[[str], Chunks]


@pytest.fixture
def make_chunks(tmp_path: Path) -> MakeChunks:
    def _make(source: str) -> Chunks:
        root = tmp_path / "chunks"
        chunk_dir = root / "chunks"
        chunk_dir.mkdir(parents=True, exist_ok=True)
        (chunk_dir / "fixture.js").write_text(source, encoding="utf-8")
        return Chunks(root)

    return _make


@pytest.fixture
def resolver_clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    clock = SimpleNamespace(now=100.0, wall=datetime(2026, 12, 8, 12, tzinfo=UTC).timestamp())
    fake_time = SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.wall)
    for mod in (backoff, download, service):
        monkeypatch.setattr(mod, "time", fake_time)
    monkeypatch.setattr(service, "_state", service.ResolverState())
    return clock


@pytest.fixture
def retry_delays(monkeypatch: pytest.MonkeyPatch, resolver_clock: SimpleNamespace) -> list[float]:
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)
        resolver_clock.now += delay
        await anyio.lowlevel.checkpoint()

    monkeypatch.setattr(download.anyio, "sleep", sleep)
    return delays
