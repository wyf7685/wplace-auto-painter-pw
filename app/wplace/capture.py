from dataclasses import dataclass
from typing import Self

lazy import bot7685_ext.wplace

from app.schemas.coords import WPLACE_TILE_SIZE, WPLACE_WORLD_SIZE, WplacePixelCoords

lazy from .template import download_tiles

_LAST_TILE = WPLACE_WORLD_SIZE // WPLACE_TILE_SIZE - 1
MAX_TILES = 16
MAX_SIDE = 8
RADIUS = WPLACE_TILE_SIZE // 2


class CaptureTooLarge(ValueError):
    """The requested image exceeds the map capture budget."""


@dataclass(frozen=True, slots=True)
class TileRange:
    """Inclusive tile indices clipped to the world before applying the budget."""

    left: int
    top: int
    right: int
    bottom: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "left", max(0, self.left))
        object.__setattr__(self, "top", max(0, self.top))
        object.__setattr__(self, "right", min(_LAST_TILE, self.right))
        object.__setattr__(self, "bottom", min(_LAST_TILE, self.bottom))
        width, height = self.right - self.left + 1, self.bottom - self.top + 1
        if width <= 0 or height <= 0:
            raise ValueError("Empty tile range")
        if max(width, height) > MAX_SIDE or width * height > MAX_TILES:
            raise CaptureTooLarge(f"Tile range too large: {width} x {height}")

    @classmethod
    def around(cls, point: WplacePixelCoords) -> Self:
        return cls.covering(point.offset(-RADIUS, -RADIUS), point.offset(RADIUS, RADIUS))

    @classmethod
    def covering(cls, start: WplacePixelCoords, end: WplacePixelCoords) -> Self:
        return cls(min(start.tlx, end.tlx), min(start.tly, end.tly), max(start.tlx, end.tlx), max(start.tly, end.tly))

    def expanded(self) -> Self:
        return type(self)(self.left - 1, self.top - 1, self.right + 1, self.bottom + 1)

    def contains(self, other: TileRange) -> bool:
        return (
            self.left <= other.left
            and self.top <= other.top
            and self.right >= other.right
            and self.bottom >= other.bottom
        )

    @property
    def origin(self) -> WplacePixelCoords:
        return WplacePixelCoords(self.left, self.top, 0, 0)

    @property
    def size(self) -> tuple[int, int]:
        return (self.right - self.left + 1) * WPLACE_TILE_SIZE, (self.bottom - self.top + 1) * WPLACE_TILE_SIZE


async def load_tiles(
    bounds: TileRange,
    cached: dict[tuple[int, int], bytes] | None = None,
) -> tuple[dict[tuple[int, int], bytes], bytes]:
    origin = bounds.origin
    last = WPLACE_TILE_SIZE - 1
    end = WplacePixelCoords(bounds.right, bounds.bottom, last, last)
    tiles: dict[tuple[int, int], bytes] = {}
    missing: list[tuple[int, int]] = []
    for key in origin.all_tile_coords(end):
        if cached is not None and (data := cached.get(key)):
            tiles[key] = data
        else:
            missing.append(key)
    if missing:
        downloaded = await download_tiles(missing)
        for key in missing:
            if not (data := downloaded.get(key)):
                raise ValueError(f"Missing map tile: {key}")
            tiles[key] = data
    png = await bot7685_ext.wplace.compose_tiles([*tiles.items()], origin.as_tuple(), end.as_tuple())
    return tiles, png
