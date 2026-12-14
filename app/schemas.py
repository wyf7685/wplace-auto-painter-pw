import functools
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self
lazy from collections.abc import Iterable
lazy from pathlib import Path, PureWindowsPath

import pydantic as pd
from pydantic import AfterValidator as _Val
from pydantic.alias_generators import to_camel
lazy from bot7685_ext.wplace import template_dimensions
lazy from bot7685_ext.wplace.consts import COLORS_ID, FREE_COLORS, PAID_COLORS, ColorName
lazy from playwright._impl._api_structures import SetCookieParam as _Cookie

lazy from app.const import TEMPLATES_DIR

SCALE_X, SCALE_Y = 325949.3234522017, -325949.3234522014
OFFSET_X, OFFSET_Y, WPLACE_TILE_SIZE = 1023999.5, 1023999.4999999999, 1000


def _from_abs(x: int, y: int) -> WplacePixelCoords:
    return WplacePixelCoords(x // WPLACE_TILE_SIZE, y // WPLACE_TILE_SIZE, x % WPLACE_TILE_SIZE, y % WPLACE_TILE_SIZE)


@dataclass(frozen=True, slots=True)
class WplacePixelCoords:
    tlx: int
    tly: int
    pxx: int
    pxy: int

    def validate_bounds(self) -> Self:
        if not (0 <= self.tlx <= 2047 and 0 <= self.tly <= 2047 and 0 <= self.pxx < 1000 and 0 <= self.pxy < 1000):
            raise ValueError(f"Invalid coords: {self.as_tuple()}")
        return self

    def human_repr(self) -> str:
        return f"({self.tlx}, {self.tly}) + ({self.pxx}, {self.pxy})"

    def to_abs(self) -> tuple[int, int]:
        return self.tlx * WPLACE_TILE_SIZE + self.pxx, self.tly * WPLACE_TILE_SIZE + self.pxy

    def offset(self, dx: int, dy: int) -> WplacePixelCoords:
        return _from_abs(self.tlx * WPLACE_TILE_SIZE + self.pxx + dx, self.tly * WPLACE_TILE_SIZE + self.pxy + dy)

    def to_lat_lon(self) -> tuple[float, float]:
        x, y = self.to_abs()
        lat = math.degrees(2 * math.atan(math.exp((y - OFFSET_Y) / SCALE_Y)) - math.pi / 2)
        return lat, math.degrees((x - OFFSET_X) / SCALE_X)

    def to_blue_marble_str(self) -> str:
        return f"(Tl X: {self.tlx}, Tl Y: {self.tly}, Px X: {self.pxx}, Px Y: {self.pxy})"

    @classmethod
    def parse(cls, s: str) -> Self:
        if len(nums := re.findall(r"-?\d+", s)) != 4:
            raise ValueError(f"Invalid coords: {s}")
        return cls(*map(int, nums)).validate_bounds()

    def fix_with(self, other: WplacePixelCoords) -> tuple[WplacePixelCoords, WplacePixelCoords]:
        (x1, y1), (x2, y2) = self.to_abs(), other.to_abs()
        return _from_abs(min(x1, x2), min(y1, y2)), _from_abs(max(x1, x2), max(y1, y2))

    def all_tile_coords(self, other: WplacePixelCoords) -> Iterable[tuple[int, int]]:
        c1, c2 = self.fix_with(other)
        return ((x, y) for x in range(c1.tlx, c2.tlx + 1) for y in range(c1.tly, c2.tly + 1))

    def as_tuple(self) -> tuple[int, int, int, int]:
        return self.tlx, self.tly, self.pxx, self.pxy

    def as_dtuple(self) -> tuple[tuple[int, int], tuple[int, int]]:
        return (self.tlx, self.tly), (self.pxx, self.pxy)


def validate_area_box(area: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    if area[0] < 0 or area[1] < 0 or area[2] <= 0 or area[3] <= 0:
        raise ValueError("selected_area requires x, y >= 0 and width, height > 0")
    return area


def _req(msg: str) -> pd.AfterValidator:
    def check(v: Any) -> Any:
        if not (s := (v.get_secret_value() if isinstance(v, pd.SecretStr) else v).strip()):
            raise ValueError(msg)
        return v if isinstance(v, pd.SecretStr) else s

    return pd.AfterValidator(check)


class _Model(pd.BaseModel):
    model_config = pd.ConfigDict(hide_input_in_errors=True)


class TemplateConfig(_Model):
    file_id: str
    alias: str | None = None
    coords: Annotated[WplacePixelCoords, _Val(WplacePixelCoords.validate_bounds)]

    @pd.field_validator("file_id")
    @classmethod
    def validate_file_id(cls, value: str) -> str:
        if not (fid := value.strip()):
            raise ValueError("template.file_id cannot be empty")
        bad = fid in {".", ".."} or any(c in fid for c in "/\\:\0")
        if bad or Path(fid).name != fid or PureWindowsPath(fid).name != fid:
            raise ValueError("template.file_id must be a plain file name")
        return fid

    @property
    def file(self) -> Path:
        return TEMPLATES_DIR / f"{self.file_id}.png"

    def read_bytes(self) -> bytes:
        return self.file.read_bytes()

    @property
    def crop_area(self) -> tuple[int, int, int, int] | None:
        return None

    def get_coords(self) -> tuple[WplacePixelCoords, WplacePixelCoords]:
        w, h = template_dimensions(self.read_bytes())
        return self.coords, self.coords.offset(w - 1, h - 1)

    def crop(self, selected: tuple[int, int, int, int]) -> CroppedTemplateConfig:
        return CroppedTemplateConfig(file_id=self.file_id, alias=self.alias, coords=self.coords, selected=selected)


class CroppedTemplateConfig(TemplateConfig):
    selected: tuple[int, int, int, int]

    @pd.model_validator(mode="after")
    def clip_selected(self) -> CroppedTemplateConfig:
        x, y, w, h = validate_area_box(self.selected)
        width, height = template_dimensions(self.read_bytes())
        if x >= width or y >= height:
            raise ValueError(f"Selected area {self.selected} does not overlap template dimensions {width}x{height}.")
        self.selected = x, y, min(w, width - x), min(h, height - y)
        return self

    @property
    def crop_area(self) -> tuple[int, int, int, int]:
        return self.selected

    def get_coords(self) -> tuple[WplacePixelCoords, WplacePixelCoords]:
        x, y, w, h = self.selected
        return (st := self.coords.offset(x, y)), st.offset(w - 1, h - 1)

    def crop(self, selected: tuple[int, int, int, int]) -> CroppedTemplateConfig:
        return super().crop((self.selected[0] + selected[0], self.selected[1] + selected[1], selected[2], selected[3]))


class WplaceCredentials(_Model):
    token: Annotated[pd.SecretStr, _req("token cannot be empty")]
    cf_clearance: pd.SecretStr | None = None

    def to_pw_cookies(self) -> list[_Cookie]:
        b: _Cookie = {"domain": ".wplace.live", "path": "/", "httpOnly": False, "secure": True, "sameSite": "Lax"}
        c = [("j", self.token), *((("cf_clearance", self.cf_clearance),) if self.cf_clearance else ())]
        return [b | {"name": k, "value": v.get_secret_value()} for k, v in c]


class PurchaseMaxChargeConfig(_Model):
    type: Literal["max_charges"]
    target_max: int | None = pd.Field(default=None, ge=0)
    retain_droplets: int = pd.Field(default=0, ge=0)


class PurchaseChargeConfig(_Model):
    type: Literal["charges"]
    retain_droplets: int = pd.Field(default=0, ge=0)


type PurchaseConfig = PurchaseMaxChargeConfig | PurchaseChargeConfig


class UserConfig(_Model):
    identifier: Annotated[str, _req("identifier cannot be empty")]
    credentials: WplaceCredentials
    template: TemplateConfig
    preferred_colors: list[ColorName] = pd.Field(default_factory=list)
    selected_area: Annotated[tuple[int, int, int, int] | None, _Val(lambda v: v and validate_area_box(v))] = None
    auto_purchase: PurchaseConfig | None = pd.Field(default=None, discriminator="type")
    paint_input_mode: Literal["click", "space_drag", "space_drag_retrace"] = "click"
    min_paint_charges: int = pd.Field(default=30, gt=0)
    max_paint_charges: int | None = pd.Field(default=None, gt=0)

    @pd.field_validator("max_paint_charges")
    @classmethod
    def validate_max_charges(cls, value: int | None, info: pd.ValidationInfo) -> int | None:
        if value is not None and (mn := info.data.get("min_paint_charges")) is not None and value < mn:
            raise ValueError("max_paint_charges must be >= min_paint_charges")
        return value

    def preferred_colors_rank(self) -> list[int]:
        ranks = [len(COLORS_ID)] * (len(COLORS_ID) + 1)
        for r, name in enumerate[ColorName](self.preferred_colors):
            ranks[COLORS_ID[name]] = r
        return ranks


class Charges(pd.BaseModel):
    model_config = pd.ConfigDict(frozen=True, hide_input_in_errors=True, alias_generator=to_camel)
    cooldown_ms: int = pd.Field(ge=0, le=1_000_000_000)
    count: float = pd.Field(ge=0, le=1_000_000_000, allow_inf_nan=False)
    max: int = pd.Field(ge=0, le=1_000_000_000)

    def remaining_secs(self) -> float:
        return self.secs_until(self.max)

    def secs_until(self, target: float) -> float:
        return max(0.0, (target - self.count) * (self.cooldown_ms / 1000.0))


class WplaceUserInfo(pd.BaseModel):
    model_config = pd.ConfigDict(frozen=True, extra="ignore", hide_input_in_errors=True, alias_generator=to_camel)
    charges: Charges
    droplets: int = pd.Field(ge=0)
    extra_colors_bitmap: int
    flags_bitmap: str
    id: int
    level: float = pd.Field(ge=0, allow_inf_nan=False)
    name: str
    pixels_painted: int = pd.Field(ge=0)
    timeout_until: pd.AwareDatetime

    def next_level_pixels(self) -> int:
        return math.ceil(math.pow(math.floor(self.level) * math.pow(30, 0.65), (1 / 0.65)) - self.pixels_painted)

    @functools.cached_property
    def own_colors(self) -> frozenset[str]:
        paid = (c for i, c in enumerate(PAID_COLORS) if self.extra_colors_bitmap & (1 << i))
        return frozenset({"Transparent", *FREE_COLORS, *paid})

    def is_timed_out(self) -> bool:
        return self.timeout_until > datetime.now(UTC)
