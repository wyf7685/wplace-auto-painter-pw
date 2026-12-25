from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.config import write_document
from app.const import DATA_DIR
from app.schemas import UserConfig

CONFIG_FILE = DATA_DIR / "events" / "2026-12_christmas-album" / "config.json"


class AlbumConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    users: list[str] | None = Field(default=None, min_length=1)
    min_energy: int = Field(default=50, ge=1)
    open_packs: bool = True
    place_stickers: bool = True
    trade_duplicates: bool = False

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
