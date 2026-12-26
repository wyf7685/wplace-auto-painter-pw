from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.config import write_document
from app.const import DATA_DIR
from app.schemas import UserConfig

CONFIG_FILE = DATA_DIR / "events" / "2026-12_christmas-album" / "config.json"


class PurchasePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    target_mice: int = Field(default=2, ge=0)
    retain_gold: int = Field(default=0, ge=0)


class Balanced(PurchasePolicy):
    type: Literal["balanced"]
    target_hours: float = Field(default=3, gt=0, le=168)


class Capacity(PurchasePolicy):
    type: Literal["capacity"]
    target_hours: float | None = Field(default=None, gt=0, le=168)
    target_max: int | None = Field(default=None, ge=100)
    buy_packs_after_target: bool = True

    @model_validator(mode="after")
    def check_target(self) -> Capacity:
        if (self.target_hours is None) == (self.target_max is None):
            raise ValueError("Set exactly one of target_hours and target_max")
        return self


class Packs(PurchasePolicy):
    type: Literal["packs"]


class AlbumConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    users: list[str] | None = Field(default=None, min_length=1)
    min_energy: int = Field(default=50, ge=1)
    auto_join: bool = False
    open_packs: bool = True
    place_stickers: bool = True
    trade_duplicates: bool = False
    auto_purchase: Balanced | Capacity | Packs | None = Field(default=None, discriminator="type")

    @classmethod
    def load(cls, path: Path = CONFIG_FILE) -> AlbumConfig:
        try:
            return cls.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            config = cls()
            path.parent.mkdir(parents=True, exist_ok=True)
            write_document(path, config.model_dump(mode="json"))
            return config

    def select_users(self, users: list[UserConfig]) -> list[UserConfig]:
        if not users:
            raise ValueError("No users in users.json")
        if self.users is None:
            return users
        selected = set(self.users)
        matches = [user for user in users if user.identifier in selected]
        if len(matches) != len(self.users):
            raise ValueError("Unknown or duplicate album user identifier")
        return matches
