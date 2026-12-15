import math
import re
from dataclasses import dataclass
from typing import NamedTuple, Self
lazy from collections.abc import Iterable

lazy from pydantic_core import PydanticCustomError

SCALE_X = 325949.3234522017
SCALE_Y = -325949.3234522014
OFFSET_X = 1023999.5
OFFSET_Y = 1023999.4999999999

WPLACE_TILE_SIZE = 1000  # Each tile spans 1000x1000 pixels


class WplaceAbsCoords(NamedTuple):
    x: int
    y: int

    def offset(self, dx: int, dy: int) -> WplaceAbsCoords:
        return WplaceAbsCoords(self.x + dx, self.y + dy)

    def to_pixel(self) -> WplacePixelCoords:
        tlx, pxx = divmod(self.x, WPLACE_TILE_SIZE)
        tly, pxy = divmod(self.y, WPLACE_TILE_SIZE)
        return WplacePixelCoords(tlx, tly, pxx, pxy)


class LatLon(NamedTuple):
    lat: float
    lon: float

    def to_pixel(self) -> WplacePixelCoords:
        return WplacePixelCoords.from_lat_lon(self.lat, self.lon)


@dataclass(frozen=True, slots=True)
class WplacePixelCoords:
    tlx: int  # tile X, 0 to 2047
    tly: int  # tile Y, 0 to 2047
    pxx: int  # pixel X within the tile, 0 to 999
    pxy: int  # pixel Y within the tile, 0 to 999

    def validate_bounds(self) -> Self:
        if not (0 <= self.tlx <= 2047 and 0 <= self.tly <= 2047):
            raise PydanticCustomError("coords_tile", "Invalid coords: tile coordinates must be between 0 and 2047")
        if not (0 <= self.pxx < WPLACE_TILE_SIZE and 0 <= self.pxy < WPLACE_TILE_SIZE):
            raise PydanticCustomError("coords_pixel", "Invalid coords: pixel coordinates must be between 0 and 999")
        return self

    def human_repr(self) -> str:
        return f"({self.tlx}, {self.tly}) + ({self.pxx}, {self.pxy})"

    def to_abs(self) -> WplaceAbsCoords:
        return WplaceAbsCoords(
            self.tlx * WPLACE_TILE_SIZE + self.pxx,
            self.tly * WPLACE_TILE_SIZE + self.pxy,
        )

    def offset(self, dx: int, dy: int) -> WplacePixelCoords:
        return self.to_abs().offset(dx, dy).to_pixel()

    def to_lat_lon(self) -> LatLon:
        x, y = self.to_abs()
        # Convert absolute pixel coordinates into Web Mercator projection coordinates.
        merc_x = (x - OFFSET_X) / SCALE_X
        merc_y = (y - OFFSET_Y) / SCALE_Y
        lon = math.degrees(merc_x)
        lat = math.degrees(2 * math.atan(math.exp(merc_y)) - math.pi / 2)
        return LatLon(lat, lon)

    def to_share_url(self, zoom: float = 20) -> str:
        lat, lon = self.to_lat_lon()
        return f"https://wplace.live/?lat={lat}&lng={lon}&zoom={zoom}"

    def to_blue_marble_str(self) -> str:
        return f"(Tl X: {self.tlx}, Tl Y: {self.tly}, Px X: {self.pxx}, Px Y: {self.pxy})"

    @classmethod
    def from_lat_lon(cls, lat: float, lon: float) -> WplacePixelCoords:
        # Project latitude/longitude into Web Mercator, then scale to absolute pixel coordinates.
        merc_x = math.radians(lon)
        merc_y = math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
        abs_x = int(merc_x * SCALE_X + OFFSET_X)
        abs_y = int(merc_y * SCALE_Y + OFFSET_Y)
        return WplaceAbsCoords(abs_x, abs_y).to_pixel()

    @classmethod
    def parse(cls, s: str) -> Self:
        number_texts = re.findall(r"-?\d+", s)
        if len(number_texts) != 4:
            if not s.strip():
                raise PydanticCustomError("coords_empty", "Invalid coords: coordinates cannot be empty")
            raise PydanticCustomError("coords_format", "Invalid coords: expected four integers")
        tlx, tly, pxx, pxy = (int(value) for value in number_texts)
        return cls(tlx, tly, pxx, pxy).validate_bounds()

    def fix_with(self, other: WplacePixelCoords) -> tuple[WplacePixelCoords, WplacePixelCoords]:
        (x1, y1), (x2, y2) = self.to_abs(), other.to_abs()
        (x1, x2), (y1, y2) = sorted((x1, x2)), sorted((y1, y2))
        return WplaceAbsCoords(x1, y1).to_pixel(), WplaceAbsCoords(x2, y2).to_pixel()

    def all_tile_coords(self, other: WplacePixelCoords) -> Iterable[tuple[int, int]]:
        coord1, coord2 = self.fix_with(other)
        yield from ((x, y) for x in range(coord1.tlx, coord2.tlx + 1) for y in range(coord1.tly, coord2.tly + 1))

    def size_with(self, other: WplacePixelCoords) -> tuple[int, int]:
        coord1, coord2 = self.fix_with(other)
        (x1, y1), (x2, y2) = coord1.to_abs(), coord2.to_abs()
        return x2 - x1 + 1, y2 - y1 + 1

    def as_tuple(self) -> tuple[int, int, int, int]:
        return self.tlx, self.tly, self.pxx, self.pxy

    def as_dtuple(self) -> tuple[tuple[int, int], tuple[int, int]]:
        return (self.tlx, self.tly), (self.pxx, self.pxy)
