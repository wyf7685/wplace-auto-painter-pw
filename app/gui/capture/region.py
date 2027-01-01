from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from app.schemas.coords import WplacePixelCoords

if TYPE_CHECKING:
    from PySide6.QtGui import QImage

    from app.wplace.capture import TileRange

    from ..config.template import Area


@dataclass(frozen=True, slots=True)
class Locations:
    count: int
    start: WplacePixelCoords
    end: WplacePixelCoords

    @property
    def single(self) -> bool:
        return self.count == 1

    def relative_to(self, origin: WplacePixelCoords) -> Area:
        x, y = self.start.to_abs()
        left, top = origin.to_abs()
        return x - left, y - top, *self.start.size_with(self.end)


@dataclass(frozen=True, slots=True)
class Frame:
    """One successful load. All selections are local to the original pixels."""

    image: QImage
    origin: WplacePixelCoords
    path: Path | None = None
    unlocked: bool = False
    bounds: TileRange | None = None
    tiles: dict[tuple[int, int], bytes] | None = None

    def intersect(self, area: Area) -> Area | None:
        x, y, w, h = area
        right, bottom = min(x + w, self.image.width()), min(y + h, self.image.height())
        x, y = max(x, 0), max(y, 0)
        if x >= right or y >= bottom:
            return None
        return x, y, right - x, bottom - y

    def filename(self, area: Area) -> str:
        x, y, w, h = area
        if self.path is not None:
            return f"{self.path.stem[:100]}_{x}_{y}_{w}x{h}.png"
        tlx, tly, pxx, pxy = self.origin.offset(x, y).as_tuple()
        return f"wplace_{tlx}_{tly}_{pxx}_{pxy}_{w}x{h}.png"
