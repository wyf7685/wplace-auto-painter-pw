"""Convert a map overlay into the same PNG input used by ordinary templates."""

import math
from pathlib import Path
from typing import Literal
lazy import base64

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat
lazy from bot7685_ext.wplace import quantize_template, template_dimensions

from app.schemas import to_camel_case
from app.schemas.coords import WPLACE_TILE_SIZE, WplaceAbsCoords, WplacePixelCoords

_MAX_BYTES = 48 * 1024 * 1024
_WORLD_SIZE = 2048 * WPLACE_TILE_SIZE


class _Bounds(BaseModel):
    model_config = ConfigDict(strict=True)

    north: FiniteFloat = Field(gt=-90, lt=90)
    south: FiniteFloat = Field(gt=-90, lt=90)
    west: FiniteFloat = Field(ge=-180, le=180)
    east: FiniteFloat = Field(ge=-180, le=180)

    def region(self) -> tuple[WplacePixelCoords, tuple[int, int]]:
        # The file stores pixel edges, not the pixel centers used by share links.
        def project(lat: float, lon: float) -> WplaceAbsCoords:
            x = (lon + 180) / 360 * _WORLD_SIZE
            y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) * (_WORLD_SIZE / 2)
            return WplaceAbsCoords(math.floor(x + 0.5), math.floor(y + 0.5))

        start = project(self.north, self.west)
        end = project(self.south, self.east)
        if not (0 <= start.x < end.x <= _WORLD_SIZE and 0 <= start.y < end.y <= _WORLD_SIZE):
            raise ValueError("Invalid map overlay bounds")
        return start.to_pixel(), (end.x - start.x, end.y - start.y)


class _Image(BaseModel):
    model_config = ConfigDict(strict=True, alias_generator=to_camel_case)

    data_url: str
    width: int = Field(gt=0)
    height: int = Field(gt=0)

    def decode(self) -> bytes:
        data = self.data_url.strip()
        if data.startswith("data:"):
            header, _, data = data.partition(",")
            if not header.startswith("data:image/") or not header.endswith(";base64"):
                raise ValueError("Invalid image data URL")
        image = base64.b64decode(data, validate=True)
        if template_dimensions(image) != (self.width, self.height):
            raise ValueError("Image dimensions do not match the overlay")
        return image


class _Share(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True, alias_generator=to_camel_case)

    id: str = Field(min_length=1)
    schema_version: Literal["1"]
    name: str
    canvas: None = None
    has_placed: bool = True
    bounds: _Bounds
    image: _Image
    color_metric: Literal["lab", "ciede2000", "compuphase"] = "lab"
    dithering: bool = False
    use_legacy_colors: Literal[False] = False
    color_palette_mode: Literal["all", "free", "template", "unlocked"] = "all"
    template_color_idxs: list[object] | None = None

    def allowed_ids(self) -> list[int] | None:
        if self.color_palette_mode == "free":
            return list(range(1, 32))
        if self.color_palette_mode == "template" and self.template_color_idxs:
            return [i for i in self.template_color_idxs if type(i) is int and 1 <= i <= 63] or None
        # Unlocks belong to the active painter, never to the shared target image.
        return None


class UnplacedTemplateError(ValueError):
    """The exported bounds describe a preview, not a confirmed map location."""


class SharedTemplate(BaseModel, frozen=True):
    name: str
    coords: WplacePixelCoords
    png: bytes
    unlocked: bool


def load_shared_template(path: Path) -> SharedTemplate:
    if not path.is_file():
        raise OSError("Expected a regular template file")
    with path.open("rb") as stream:
        size_bytes = stream.seek(0, 2)
        if size_bytes > _MAX_BYTES:
            raise ValueError("Template exceeds 48 MiB")
        stream.seek(0)
        share = _Share.model_validate_json(stream.read(size_bytes))
    if not share.name.strip() or share.id.startswith("personal-hq:"):
        raise ValueError("Invalid map template")
    if not share.has_placed:
        raise UnplacedTemplateError("Place the template on the map before exporting it")
    coords, size = share.bounds.region()
    png = quantize_template(
        share.image.decode(),
        size=size,
        color_metric=share.color_metric,
        dithering=share.dithering,
        allowed_color_ids=share.allowed_ids(),
    )
    return SharedTemplate(
        name=share.name.strip(),
        coords=coords,
        png=png,
        unlocked=share.color_palette_mode == "unlocked",
    )
