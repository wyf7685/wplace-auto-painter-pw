from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas import to_camel_case

START = datetime(2026, 12, 24, 15, tzinfo=UTC)
END = START + timedelta(days=7)
ALBUM_SIZE = 50

type PurchasePhase = Literal["production", "surplus", "reset", "liquidation"]


class Player(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True, alias_generator=to_camel_case)

    energy: int
    charge_at: int | None = Field(default=None)
    gold: int
    bar: int
    clicks: int
    packs: int
    copies: int
    placed: set[str]
    stock: dict[str, int]
    upgrades: list[str]
    mice: int = Field(default=0, ge=0)
    fever_energy: int = Field(default=0)
    fever_until: int | None = Field(default=None)

    def spare(self, sticker: str) -> int:
        return self.stock.get(sticker, 0) - int(sticker not in self.placed)

    @property
    def capacity(self) -> int:
        return 100 + 15 * self.upgrades.count("cell")

    def target(self, minimum: int) -> int:
        return min(minimum, self.capacity)

    @property
    def recharge_seconds(self) -> float:
        base = 50 if "recharge" in self.upgrades else 60
        return int(base * 1000 * 0.9 ** min(self.copies, 5)) / 1000

    def wait_seconds(self, minimum: int) -> float:
        return max(1, self.target(minimum) - self.energy) * self.recharge_seconds


class AlbumResponse(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    now: int
    day: int | None = Field(default=None, ge=1)
    me: Player | None
    result: object = Field(default=None, repr=False)

    @property
    def opens(self) -> list[object] | None:
        value = self.result.get("opens") if isinstance(self.result, dict) else None
        return value if isinstance(value, list) else None

    @property
    def time(self) -> datetime:
        return datetime.fromtimestamp(self.now / 1000, UTC)

    @property
    def fever(self) -> bool:
        return bool(self.me and self.me.fever_energy and (not self.me.fever_until or self.me.fever_until > self.now))
