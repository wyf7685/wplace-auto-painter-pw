import base64
import functools
import math
import re
from datetime import UTC, datetime

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
lazy from bot7685_ext.wplace.consts import FREE_COLORS, PAID_COLORS


def alias_generator(name: str) -> str:
    return re.sub(r"_([a-z])", lambda m: m[1].upper(), name)


class Charges(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True, alias_generator=alias_generator)

    cooldown_ms: int = Field(ge=0, le=1_000_000_000)
    count: float = Field(ge=0, le=1_000_000_000, allow_inf_nan=False)
    max: int = Field(ge=0, le=1_000_000_000)

    def remaining_secs(self) -> float:
        """Seconds until charges are fully replenished."""
        return self.secs_until(self.max)

    def secs_until(self, target: float) -> float:
        """Seconds until `count` reaches `target`; 0 if already there."""
        return max(0.0, (target - self.count) * (self.cooldown_ms / 1000.0))


class WplaceUserInfo(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", hide_input_in_errors=True, alias_generator=alias_generator)

    charges: Charges
    droplets: int = Field(ge=0)
    extra_colors_bitmap: int
    flags_bitmap: str
    id: int
    level: float = Field(ge=0, allow_inf_nan=False)
    name: str
    pixels_painted: int = Field(ge=0)
    timeout_until: AwareDatetime

    def next_level_pixels(self) -> int:
        return math.ceil(math.pow(math.floor(self.level) * math.pow(30, 0.65), (1 / 0.65)) - self.pixels_painted)

    @functools.cached_property
    def own_flags(self) -> frozenset[int]:
        b = base64.b64decode(self.flags_bitmap.encode("ascii"))
        return frozenset(i for i in range(len(b) * 8) if b[-(i // 8) - 1] & (1 << (i % 8)))

    @functools.cached_property
    def own_colors(self) -> frozenset[str]:
        bitmap = self.extra_colors_bitmap
        paid = {color for idx, color in enumerate(PAID_COLORS) if bitmap & (1 << idx)}
        return frozenset({"Transparent"} | set(FREE_COLORS) | paid)

    def is_timed_out(self) -> bool:
        return self.timeout_until > datetime.now(UTC)
