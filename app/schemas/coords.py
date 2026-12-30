import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import NamedTuple, Self
lazy from urllib.parse import parse_qs, urlsplit

lazy from .errors import ValidationErrorCode

SCALE_X = 325949.3234522017
SCALE_Y = -325949.3234522014
OFFSET_X = 1023999.5
OFFSET_Y = 1023999.4999999999

WPLACE_TILE_SIZE = 1000  # Each tile spans 1000x1000 pixels
WPLACE_WORLD_SIZE = 2048 * WPLACE_TILE_SIZE


class WplaceAbsCoords(NamedTuple):
    x: int
    y: int

    def offset(self, dx: int, dy: int) -> WplaceAbsCoords:
        return WplaceAbsCoords(self.x + dx, self.y + dy)

    def to_pixel(self) -> WplacePixelCoords:
        return WplacePixelCoords.from_abs(self.x, self.y)


class LatLon(NamedTuple):
    lat: float
    lon: float

    @classmethod
    def from_share_url(cls, text: str) -> Self:
        try:
            url = urlsplit(text)
            if url.scheme != "https" or url.netloc.lower() != "wplace.live" or url.path not in ("", "/"):
                raise ValueError
            query = parse_qs(url.query, keep_blank_values=True)
            (lat,) = query["lat"]
            (lng,) = query["lng"]
            point = cls(float(lat), float(lng))
        except KeyError, ValueError:
            raise ValidationErrorCode.COORDS_FORMAT.error() from None
        if not (-90 < point.lat < 90 and -180 <= point.lon < 180):
            raise ValidationErrorCode.COORDS_FORMAT.error()
        return point

    def to_pixel(self) -> WplacePixelCoords:
        return WplacePixelCoords.from_lat_lon(self.lat, self.lon)


def project_lat_lon(lat: float, lon: float) -> tuple[float, float]:
    """Project to continuous pixel coordinates measured from the world's top-left edge."""
    x = (lon + 180) / 360 * WPLACE_WORLD_SIZE
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) * (WPLACE_WORLD_SIZE / 2)
    return x, y


@dataclass(frozen=True, slots=True)
class WplacePixelCoords:
    tlx: int  # tile X, 0 to 2047
    tly: int  # tile Y, 0 to 2047
    pxx: int  # pixel X within the tile, 0 to 999
    pxy: int  # pixel Y within the tile, 0 to 999

    def validate_bounds(self) -> Self:
        if not (0 <= self.tlx <= 2047 and 0 <= self.tly <= 2047):
            raise ValidationErrorCode.COORDS_TILE.error()
        if not (0 <= self.pxx < WPLACE_TILE_SIZE and 0 <= self.pxy < WPLACE_TILE_SIZE):
            raise ValidationErrorCode.COORDS_PIXEL.error()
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
    def from_abs(cls, x: int, y: int) -> Self:
        tlx, pxx = divmod(x, WPLACE_TILE_SIZE)
        tly, pxy = divmod(y, WPLACE_TILE_SIZE)
        return cls(tlx, tly, pxx, pxy)

    @classmethod
    def from_lat_lon(cls, lat: float, lon: float) -> Self:
        x, y = project_lat_lon(lat, lon)
        return cls.from_abs(math.floor(x), math.floor(y))

    @classmethod
    def parse(cls, s: str) -> Self:
        if "://" in s or "?" in s:
            return cls.from_lat_lon(*LatLon.from_share_url(s.strip())).validate_bounds()

        number_texts = re.findall(r"-?\d+", s)
        if len(number_texts) != 4:
            if not s.strip():
                raise ValidationErrorCode.COORDS_EMPTY.error()
            raise ValidationErrorCode.COORDS_FORMAT.error()
        tlx, tly, pxx, pxy = (int(value) for value in number_texts)
        return cls(tlx, tly, pxx, pxy).validate_bounds()

    @classmethod
    def bounding_box(cls, points: Iterable[WplacePixelCoords]) -> tuple[Self, Self]:
        iterator = iter(points)
        first = next(iterator, None)
        if first is None:
            raise ValueError("Cannot bound an empty set of pixels")
        left, top = right, bottom = first.to_abs()
        for point in iterator:
            x, y = point.to_abs()
            left, top = min(left, x), min(top, y)
            right, bottom = max(right, x), max(bottom, y)
        return cls.from_abs(left, top), cls.from_abs(right, bottom)

    def fix_with(self, other: WplacePixelCoords) -> tuple[WplacePixelCoords, WplacePixelCoords]:
        return self.bounding_box((self, other))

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
