from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import httpx2
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage

import app.wplace.template as template
from app.schemas import WplacePixelCoords
from app.wplace.capture import CaptureTooLarge, TileRange, load_tiles


def test_point_radius_includes_both_endpoints_and_clips_at_world_edges() -> None:
    assert TileRange.around(WplacePixelCoords(7, 8, 499, 500)) == TileRange(6, 8, 7, 9)
    assert TileRange.around(WplacePixelCoords(0, 0, 0, 0)) == TileRange(0, 0, 0, 0)
    corner = TileRange.around(WplacePixelCoords(2047, 2047, 999, 999))
    assert corner == TileRange(2047, 2047, 2047, 2047)
    assert corner.expanded() == TileRange(2046, 2046, 2047, 2047)


def test_covering_and_expansion_use_whole_tiles() -> None:
    bounds = TileRange.covering(WplacePixelCoords(5, 7, 0, 999), WplacePixelCoords(4, 8, 999, 0))
    assert bounds == TileRange(4, 7, 5, 8)
    expanded = bounds.expanded()
    assert expanded.origin == WplacePixelCoords(3, 6, 0, 0)
    assert expanded.size == (4000, 4000)
    assert expanded.contains(bounds)
    assert bounds.contains(bounds)
    assert not bounds.contains(expanded)
    with pytest.raises(CaptureTooLarge):
        expanded.expanded()


@pytest.mark.parametrize(("right", "bottom"), [(8, 0), (0, 8), (5, 2)])
def test_capture_budget_limits_each_side_and_area(right: int, bottom: int) -> None:
    assert TileRange(0, 0, 7, 1).size == (8000, 2000)
    with pytest.raises(CaptureTooLarge):
        TileRange.covering(WplacePixelCoords(0, 0, 999, 999), WplacePixelCoords(right, bottom, 0, 0))


def _tile(tmp_path: Path, x: int, color: Qt.GlobalColor) -> bytes:
    image = QImage(1000, 1000, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    image.setPixelColor(x, 3, QColor(color))
    path = tmp_path / f"{x}.png"
    assert image.save(str(path))
    return path.read_bytes()


def _serve_tiles(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx2.Request], httpx2.Response]) -> None:
    client_type = httpx2.AsyncClient

    def client(**kwargs: Any) -> httpx2.AsyncClient:
        return client_type(**kwargs, transport=httpx2.MockTransport(handler), trust_env=False)

    monkeypatch.setattr(template.GlobalConfig, "load", lambda: SimpleNamespace(proxy=None))
    monkeypatch.setattr(httpx2, "AsyncClient", client)


def test_expansion_only_fetches_missing_tiles_and_preserves_transparency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    left = _tile(tmp_path, 999, Qt.GlobalColor.red)
    right = _tile(tmp_path, 0, Qt.GlobalColor.blue)
    cached = {(0, 0): left, (3, 0): right}
    requests: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request.url.path)
        return httpx2.Response(200, content=right)

    _serve_tiles(monkeypatch, handler)
    bounds = TileRange(0, 0, 0, 0).expanded()
    tiles, png = anyio.run(load_tiles, bounds, cached)
    assert sorted(requests) == [f"/files/s0/tiles/{key}.png" for key in ("0/1", "1/0", "1/1")]
    assert tiles == {(0, 0): left, (0, 1): right, (1, 0): right, (1, 1): right}
    assert cached == {(0, 0): left, (3, 0): right}
    image = QImage.fromData(png)
    assert (image.width(), image.height()) == bounds.size
    assert image.pixelColor(998, 3) == QColor(Qt.GlobalColor.transparent)
    assert image.pixelColor(999, 3) == QColor(Qt.GlobalColor.red)
    assert image.pixelColor(1000, 3) == QColor(Qt.GlobalColor.blue)
    assert image.pixelColor(1001, 3) == QColor(Qt.GlobalColor.transparent)
    assert image.pixelColor(1000, 1003) == QColor(Qt.GlobalColor.blue)


def test_request_failure_keeps_previous_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tile = _tile(tmp_path, 0, Qt.GlobalColor.red)
    cached = {(5, 5): tile}

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/7/5.png"):
            raise OSError("connection interrupted")
        return httpx2.Response(200, content=tile)

    _serve_tiles(monkeypatch, handler)
    with pytest.raises(ExceptionGroup) as failure:
        anyio.run(load_tiles, TileRange(5, 5, 7, 5), cached)
    assert failure.value.subgroup(OSError) is not None
    assert cached == {(5, 5): tile}


def test_empty_response_is_not_a_transparent_tile(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve_tiles(monkeypatch, lambda _: httpx2.Response(204))
    with pytest.raises(ValueError, match="Missing map tile"):
        anyio.run(load_tiles, TileRange(1, 1, 1, 1))
