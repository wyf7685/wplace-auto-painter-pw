from threading import RLock
from typing import Any, ClassVar, Literal
lazy import contextlib
lazy from collections import Counter
lazy from pathlib import Path
lazy from urllib.parse import SplitResult, urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas import UserConfig
from app.schemas.user import WplaceCredentials
lazy from app.browser.manager import proxy_settings
lazy from app.config_storage import read_document, write_document
lazy from app.const import GLOBAL_CONFIG_FILE, GLOBAL_SCHEMA_FILE, TEMPLATES_DIR, USERS_CONFIG_FILE, USERS_SCHEMA_FILE
lazy from app.exception import ConfigParseFailed, NoUsersConfigured, UserTemplateInvalid
lazy from app.log import get_log_level, logger
lazy from app.template_store import (
    TemplatePlan,
    TemplateSaveError,
    TemplateTransaction,
    image_dimensions,
    is_template_id,
    prune_orphan_templates,
    read_image,
)

users_lock = RLock()
_global_lock = RLock()


def proxy_url(value: str | None) -> str | None:
    """Normalize browser shorthand without rewriting the user's saved proxy setting."""
    if not value:
        return None
    if "://" not in value:
        return f"http://{value}"
    scheme, address = value.split("://", 1)
    if scheme.lower() in {"socks", "socks5h"}:
        return f"socks5://{address}"
    return value


DEFAULT_PROXY_PORTS = {"http": 80, "socks5": 1080}


def parse_proxy(value: str) -> SplitResult:
    """Validate the endpoint without including credentials in errors."""
    if any(ord(ch) < 0x20 or ch.isspace() for ch in value):
        raise ValueError("invalid proxy URL")
    try:
        parsed = urlsplit(proxy_url(value) or "")
        port = parsed.port
    except ValueError:
        raise ValueError("invalid proxy URL") from None
    if (
        parsed.scheme not in DEFAULT_PROXY_PORTS
        or not parsed.hostname
        or port == 0
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("invalid proxy URL")
    return parsed


class GlobalConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    _cache: ClassVar[GlobalConfig | None] = None

    browser: Literal["chromium", "firefox", "webkit", "chrome", "msedge"] = Field(
        default="chromium", description="Playwright browser type to use"
    )
    proxy: str | None = Field(default=None, description="Optional HTTP or SOCKS5 proxy URL")
    log_level: Literal["TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="DEBUG", description="Logging level for console"
    )
    check_update: bool = Field(default=True, description="Whether to check for updates")
    disable_notifications: bool = Field(
        default=False,
        description="Whether to disable desktop notifications (not recommended)",
    )
    language: Literal["zh_CN", "en_US"] = Field(
        default="zh_CN",
        description="Application language code",
    )

    @field_validator("proxy")
    @classmethod
    def validate_proxy(cls, value: str | None) -> str | None:
        if value is None:
            return None
        candidate = value.strip()
        if not candidate:
            return None
        parse_proxy(candidate)
        return candidate

    @classmethod
    def load(cls) -> GlobalConfig:
        with _global_lock:
            if cls._cache is None:
                cls._cache = cls.model_validate(read_global_document(GLOBAL_CONFIG_FILE))
            return cls._cache

    def save(self, *, path: Path | None = None) -> None:
        target = GLOBAL_CONFIG_FILE if path is None else path
        document = {"$schema": GLOBAL_SCHEMA_FILE.name} | self.model_dump()
        with _global_lock:
            write_document(target, document)
            if target == GLOBAL_CONFIG_FILE:
                GlobalConfig._cache = self.model_copy()
                get_log_level.cache_clear()
                proxy_settings.cache_clear()


class UsersConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    _cache: ClassVar[tuple[UsersConfig, dict[str, Any]] | None] = None
    users: list[UserConfig] = Field(default_factory=list, description="List of user configurations")

    @model_validator(mode="after")
    def validate_users(self) -> UsersConfig:
        duplicates = {id for id, cnt in Counter(u.identifier for u in self.users).items() if cnt > 1}
        if duplicates:
            raise ValueError(f"duplicate user identifier(s): {', '.join(sorted(duplicates))}")

        return self

    @classmethod
    def load(cls, *, startup: bool = False) -> UsersConfig:
        with users_lock:
            if cls._cache is None or startup:
                document = read_users_document(USERS_CONFIG_FILE, startup=startup)
                cls._cache = cls.model_validate(document), document
            return cls._cache[0]

    def save(self, *, path: Path | None = None) -> None:
        target = USERS_CONFIG_FILE if path is None else path
        with users_lock:
            document = {"$schema": USERS_SCHEMA_FILE.name} | self.model_dump()
            self.commit_document(target, document)

    def commit_document(self, path: Path, document: dict[str, Any]) -> None:
        write_document(path, document)
        if path == USERS_CONFIG_FILE:
            UsersConfig._cache = self, document

    @classmethod
    def committed_credentials(cls, path: Path) -> dict[str, WplaceCredentials]:
        # Only the active painter can refresh credentials, and it always loads the cache first.
        with users_lock:
            if path != USERS_CONFIG_FILE or cls._cache is None:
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
                values = credentials.model_dump()
                validated = WplaceCredentials.model_validate(values)
                users = latest.users.copy()
                users[index] = user.model_copy(update={"credentials": validated})
                candidate = latest.model_copy(update={"users": users})
                rows = document["users"].copy()
                row = rows[index]
                rows[index] = row | {"credentials": row["credentials"] | values}
                candidate.commit_document(USERS_CONFIG_FILE, document | {"users": rows})
                return True
            return False


def _read_upgrade_document(path: Path) -> dict[str, Any] | None:
    try:
        return read_document(path)
    except FileNotFoundError:
        return None


def migration_complete() -> bool:
    """Inspect committed data without triggering migrations or consulting the runtime caches."""
    with users_lock, _global_lock:
        try:
            settings = _read_upgrade_document(GLOBAL_CONFIG_FILE)
            document = _read_upgrade_document(USERS_CONFIG_FILE)
            if settings is None or document is None:
                try:
                    GLOBAL_CONFIG_FILE.with_name("config.json").stat()
                except FileNotFoundError:
                    pass
                else:
                    return False
            if settings is not None:
                GlobalConfig.model_validate(settings)
            if document is None:
                return True
            users = UsersConfig.model_validate(document)
            return all(is_template_id(user.template.file_id) for user in users.users)
        except OSError, TypeError, ValueError:
            return False


def read_global_document(path: Path) -> dict[str, Any]:
    with _global_lock:
        try:
            return read_document(path)
        except FileNotFoundError:
            return {}


def read_users_document(path: Path, templates_dir: Path | None = None, *, startup: bool = False) -> dict[str, Any]:
    with users_lock:
        try:
            document = read_document(path)
        except FileNotFoundError:
            return {}
        return _migrate_templates(document, path, templates_dir, startup=startup)


def _migrate_templates(
    document: dict[str, Any], path: Path, templates_dir: Path | None, *, startup: bool
) -> dict[str, Any]:
    """Copy legacy templates to UUID filenames before switching their references."""
    users = document.get("users")
    if not isinstance(users, list):
        return document

    # TODO(v0.4.0): Remove legacy template migration after the v0.3.x compatibility window.
    directory = TEMPLATES_DIR if templates_dir is None else templates_dir
    legacy: list[int] = []
    changed = False
    for index, user in enumerate(users):
        template = user.get("template") if isinstance(user, dict) else None
        if not isinstance(template, dict):
            continue
        file_id = template.get("file_id")
        if not isinstance(file_id, str) or not (name := file_id.strip()):
            continue
        if is_template_id(name):
            continue
        legacy.append(index)
        if "alias" not in template:
            template["alias"] = name
            changed = True

    if legacy or startup:
        try:
            config = UsersConfig.model_validate(document, extra="ignore")
        except ValueError:
            # The editor can repair incomplete drafts; never rewrite them on load.
            return document
        imports: dict[str, TemplatePlan] = {}
        for index in legacy:
            user_config = config.users[index]
            old_id = user_config.template.file_id
            if old_id not in imports:
                source = directory / f"{old_id}.png"
                try:
                    data = read_image(source)
                    if image_dimensions(data) is None:
                        continue
                    imports[old_id] = TemplatePlan.from_content(directory, user_config.identifier, data)
                except OSError as exc:
                    logger.opt(exception=exc).warning("Cannot migrate template; source={!s}", source)
                    continue
            file_id = imports[old_id].target.stem
            user_config.template.file_id = file_id
            users[index]["template"]["file_id"] = file_id

        if changed or imports:
            try:
                with TemplateTransaction(directory).publish(tuple(imports.values()), path):
                    config.commit_document(path, document)
            except OSError, TemplateSaveError:
                logger.opt(exception=True).warning("Template migration failed; config_file={!s}", path)
                # The replacement may have succeeded before reporting an error.
                return read_document(path)
        if startup and config.users:
            referenced = {user.template.file_id for user in config.users}
            if all(is_template_id(name) for name in referenced):
                # TODO(v0.4.0): Stop retaining templates referenced by config.json for rollback.
                legacy_path = path.with_name("config.json")
                if legacy_path != path and legacy_path.exists():
                    try:
                        previous = UsersConfig.model_validate(read_document(legacy_path), extra="ignore")
                    except OSError, ValueError, TypeError:
                        logger.opt(exception=True).warning("Skipping template cleanup; config_file={!s}", legacy_path)
                        return document
                    referenced.update(user.template.file_id for user in previous.users)
                prune_orphan_templates(directory, referenced)
    return document


def export_config_schema() -> None:
    for path, model in ((GLOBAL_SCHEMA_FILE, GlobalConfig), (USERS_SCHEMA_FILE, UsersConfig)):
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            write_document(path, model.model_json_schema())


def load_runtime_config(*, startup: bool = False) -> UsersConfig:
    try:
        GlobalConfig.load()
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigParseFailed(f"Failed to load {GLOBAL_CONFIG_FILE}", section="global") from exc
    try:
        return UsersConfig.load(startup=startup)
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigParseFailed(f"Failed to load {USERS_CONFIG_FILE}", section="users") from exc


def ensure_config_ready() -> None:
    cfg = load_runtime_config()
    if len(cfg.users) == 0:
        raise NoUsersConfigured("No users configured")

    for user in cfg.users:
        tp = user.template
        if not tp.file_id or not tp.file.is_file() or tp.file.stat().st_size == 0:
            raise UserTemplateInvalid(f"Template image is missing or invalid for user: {user.identifier}")
