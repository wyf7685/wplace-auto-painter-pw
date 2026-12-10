from typing import Annotated, ClassVar, Literal
lazy import contextlib
lazy import json
lazy import os
lazy import tempfile
lazy from collections import Counter
lazy from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas import UserConfig
from app.schemas.fields import FieldKind
lazy from app.browser.manager import proxy_settings
lazy from app.const import CONFIG_FILE, CONFIG_SCHEMA_FILE
lazy from app.exception import ConfigNotFound, ConfigParseFailed, NoUsersConfigured, UserTemplateInvalid
lazy from app.log import get_log_level
lazy from app.utils.func import SecretStrEncoder


class Config(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    _cache: ClassVar[Config | None] = None

    users: list[UserConfig] = Field(description="List of user configurations")
    browser: Annotated[
        Literal["chromium", "firefox", "webkit", "chrome", "msedge"],
        FieldKind.ENUM,
    ] = Field(default="chromium", description="Playwright browser type to use")
    proxy: Annotated[str | None, FieldKind.TEXT] = Field(
        default=None, description="Optional proxy server URL to access wplace"
    )
    log_level: Annotated[
        Literal["TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        FieldKind.ENUM,
    ] = Field(default="DEBUG", description="Logging level for console")
    check_update: Annotated[bool, FieldKind.BOOL] = Field(default=True, description="Whether to check for updates")
    disable_notifications: Annotated[bool, FieldKind.BOOL] = Field(
        default=False,
        description="Whether to disable desktop notifications (not recommended)",
    )
    language: Annotated[Literal["zh_CN", "en_US"], FieldKind.ENUM] = Field(
        default="zh_CN",
        description="Application language code",
    )

    @model_validator(mode="after")
    def validate_users(self) -> Config:
        if not self.users:
            raise ValueError("users cannot be empty")

        duplicates = {id for id, cnt in Counter(u.identifier for u in self.users).items() if cnt > 1}
        if duplicates:
            raise ValueError(f"duplicate user identifier(s): {', '.join(sorted(duplicates))}")

        return self

    @classmethod
    def load(cls) -> Config:
        if cls._cache is None:
            cls._cache = cls.model_validate_json(CONFIG_FILE.read_text("utf-8"), extra="ignore")
        return cls._cache

    def save(self, *, path: Path | None = None) -> None:
        target = CONFIG_FILE if path is None else Path(path)
        contents = json.dumps(
            {"$schema": CONFIG_SCHEMA_FILE.relative_to(CONFIG_FILE.parent).as_posix()} | self.model_dump(),
            indent=2,
            ensure_ascii=False,
            cls=SecretStrEncoder,
        )
        fd = -1
        temporary: Path | None = None
        try:
            fd, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
            temporary = Path(temporary_name)
            stream = os.fdopen(fd, "w", encoding="utf-8")
            fd = -1
            with stream:
                stream.write(contents)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(target)
            temporary = None
        finally:
            if fd >= 0:
                os.close(fd)
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink()

        Config._cache = self
        get_log_level.cache_clear()
        proxy_settings.cache_clear()


def export_config_schema() -> None:
    with contextlib.suppress(Exception):
        CONFIG_SCHEMA_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_SCHEMA_FILE.write_text(json.dumps(Config.model_json_schema()), encoding="utf-8")


def ensure_config_ready() -> None:
    if not CONFIG_FILE.is_file():
        raise ConfigNotFound(f"Config file not found: {CONFIG_FILE}")

    try:
        cfg = Config.load()
    except Exception as exc:
        raise ConfigParseFailed("Failed to load config file") from exc

    if len(cfg.users) == 0:
        raise NoUsersConfigured("No users configured")

    for user in cfg.users:
        tp = user.template
        if not tp.file_id or not tp.file.is_file() or tp.file.stat().st_size == 0:
            raise UserTemplateInvalid(f"Template image is missing or invalid for user: {user.identifier}")
