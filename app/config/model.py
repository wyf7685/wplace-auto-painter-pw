import contextlib
from collections import Counter
from threading import RLock
from typing import Any, ClassVar, LiteralString, override

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.i18n import LanguageCode, TranslatableEnum
from app.schemas import UserConfig, WplaceCredentials
from app.schemas.errors import ValidationErrorCode
from app.schemas.user import CREDENTIALS_STORAGE_CONTEXT
lazy from app import const
lazy from app.exception import ConfigParseFailed, NoUsersConfigured, UserTemplateInvalid
lazy from app.log import get_log_level
lazy from app.proxy import ProxyError, parse_proxy

lazy from .storage import read_document, write_document
lazy from .templates import prune_orphan_templates

_PROXY_ERRORS = {
    "https": ValidationErrorCode.PROXY_HTTPS,
    "scheme": ValidationErrorCode.PROXY_SCHEME,
    "host": ValidationErrorCode.PROXY_HOST,
    "port": ValidationErrorCode.PROXY_PORT,
    "components": ValidationErrorCode.PROXY_COMPONENTS,
    "characters": ValidationErrorCode.PROXY_CHARACTERS,
    "format": ValidationErrorCode.PROXY_FORMAT,
}

users_lock = RLock()
_global_lock = RLock()


class BrowserType(TranslatableEnum, tr_prefix="config.choice.browser"):
    CHROMIUM = "chromium"
    FIREFOX = "firefox"
    WEBKIT = "webkit"
    CHROME = "chrome"
    MSEDGE = "msedge"


class LogLevel(TranslatableEnum, tr_prefix="config.choice.log_level"):
    TRACE = "TRACE"
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"

    @override
    def tr_key(self) -> LiteralString:
        return super().tr_key().lower()


class ThemeMode(TranslatableEnum, tr_prefix="config.choice.theme"):
    AUTO = "auto"
    LIGHT = "light"
    DARK = "dark"


class GlobalConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    _cache: ClassVar[GlobalConfig | None] = None

    browser: BrowserType = Field(default=BrowserType.CHROMIUM, description="Playwright browser type to use")
    proxy: str | None = Field(default=None, description="Optional HTTP or SOCKS5 proxy URL")
    log_level: LogLevel = Field(default=LogLevel.DEBUG, description="Logging level for console")
    check_update: bool = Field(default=True, description="Whether to check for updates")
    disable_notifications: bool = Field(
        default=False,
        description="Whether to disable desktop notifications (not recommended)",
    )
    language: LanguageCode = Field(
        default=LanguageCode.ZH_CN,
        description="Application language code",
    )
    theme: ThemeMode = Field(
        default=ThemeMode.AUTO,
        description="Application color theme",
    )

    @field_validator("proxy")
    @classmethod
    def validate_proxy(cls, value: str | None) -> str | None:
        if value is None:
            return None
        candidate = value.strip()
        if not candidate:
            return None
        try:
            parse_proxy(candidate)
        except ProxyError as exc:
            raise _PROXY_ERRORS[exc.code].error() from None
        return candidate

    @classmethod
    def load(cls) -> GlobalConfig:
        with _global_lock:
            if cls._cache is None:
                cls._cache = cls.model_validate(read_document(const.GLOBAL_CONFIG_FILE))
            return cls._cache

    def save(self) -> None:
        document = {"$schema": const.GLOBAL_SCHEMA_FILE.name} | self.model_dump()
        with _global_lock:
            write_document(const.GLOBAL_CONFIG_FILE, document)
            GlobalConfig._cache = self.model_copy()
            get_log_level.cache_clear()


class UsersConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    _cache: ClassVar[tuple[UsersConfig, dict[str, Any]] | None] = None
    users: list[UserConfig] = Field(default_factory=list, description="List of user configurations")

    @model_validator(mode="after")
    def validate_users(self) -> UsersConfig:
        duplicates = {id for id, cnt in Counter(u.identifier for u in self.users).items() if cnt > 1}
        if duplicates:
            raise ValidationErrorCode.IDENTIFIER_DUPLICATE.error(names=", ".join(sorted(duplicates)))

        return self

    @classmethod
    def load(cls, *, startup: bool = False) -> UsersConfig:
        with users_lock:
            if cls._cache is None or startup:
                document = read_document(const.USERS_CONFIG_FILE)
                config = cls.model_validate(document)
                if startup:
                    prune_orphan_templates(config.users)
                cls._cache = config, document
            return cls._cache[0]

    def save(self) -> None:
        with users_lock:
            document = {"$schema": const.USERS_SCHEMA_FILE.name} | self.model_dump(context=CREDENTIALS_STORAGE_CONTEXT)
            UsersConfig._commit_document(self, document)

    @classmethod
    def _commit_document(cls, config: UsersConfig, document: dict[str, Any]) -> None:
        write_document(const.USERS_CONFIG_FILE, document)
        cls._cache = config, document

    @classmethod
    def committed_credentials(cls) -> dict[str, WplaceCredentials]:
        # Only the active painter can refresh credentials, and it always loads the cache first.
        with users_lock:
            if cls._cache is None:
                return {}
            return {user.identifier: user.credentials for user in cls._cache[0].users}

    @classmethod
    def update_credentials(
        cls, identifier: str, credentials: WplaceCredentials, *, expected: WplaceCredentials
    ) -> bool:
        with users_lock:
            if cls._cache is None:
                cls.load()
            assert cls._cache is not None
            latest, document = cls._cache
            for index, user in enumerate(latest.users):
                if user.identifier != identifier:
                    continue
                if user.credentials != expected:
                    return False
                # Copy only the changed path; keep unknown fields and publish after replace succeeds.
                values = credentials.model_dump(context=CREDENTIALS_STORAGE_CONTEXT)
                validated = WplaceCredentials.model_validate(values)
                users = latest.users.copy()
                users[index] = user.model_copy(update={"credentials": validated})
                candidate = latest.model_copy(update={"users": users})
                rows = document["users"].copy()
                row = rows[index]
                rows[index] = row | {"credentials": row["credentials"] | values}
                cls._commit_document(candidate, document | {"users": rows})
                return True
            return False


def read_global_document() -> dict[str, Any]:
    with _global_lock:
        return read_document(const.GLOBAL_CONFIG_FILE)


def read_users_document(*, startup: bool = False) -> dict[str, Any]:
    with users_lock:
        document = read_document(const.USERS_CONFIG_FILE)
        if startup:
            try:
                config = UsersConfig.model_validate(document)
            except ValidationError:
                # The editor can repair invalid drafts, but they cannot establish which files are live.
                return document
            prune_orphan_templates(config.users)
        return document


def export_config_schema() -> None:
    for path, model in ((const.GLOBAL_SCHEMA_FILE, GlobalConfig), (const.USERS_SCHEMA_FILE, UsersConfig)):
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            write_document(path, model.model_json_schema())


def load_runtime_config(*, startup: bool = False) -> UsersConfig:
    try:
        GlobalConfig.load()
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigParseFailed(f"Failed to load {const.GLOBAL_CONFIG_FILE}", section="global") from exc
    try:
        return UsersConfig.load(startup=startup)
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigParseFailed(f"Failed to load {const.USERS_CONFIG_FILE}", section="users") from exc


def ensure_config_ready() -> None:
    cfg = load_runtime_config()
    if len(cfg.users) == 0:
        raise NoUsersConfigured("No users configured")

    for user in cfg.users:
        tp = user.template
        if not tp.file_id or not tp.file.is_file() or tp.file.stat().st_size == 0:
            raise UserTemplateInvalid(f"Template image is missing or invalid for user: {user.identifier}")
