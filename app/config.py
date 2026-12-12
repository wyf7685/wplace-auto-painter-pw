from threading import RLock
from typing import Any, ClassVar, Literal
lazy import contextlib
lazy from collections import Counter
lazy from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas import UserConfig
lazy from app.browser.manager import proxy_settings
lazy from app.config_storage import read_document, write_document
lazy from app.const import GLOBAL_CONFIG_FILE, GLOBAL_SCHEMA_FILE, TEMPLATES_DIR, USERS_CONFIG_FILE, USERS_SCHEMA_FILE
lazy from app.exception import ConfigParseFailed, NoUsersConfigured, UserTemplateInvalid
lazy from app.log import get_log_level, logger
lazy from app.schemas.user import WplaceCredentials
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


class GlobalConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    _cache: ClassVar[GlobalConfig | None] = None

    browser: Literal["chromium", "firefox", "webkit", "chrome", "msedge"] = Field(
        default="chromium", description="Playwright browser type to use"
    )
    proxy: str | None = Field(default=None, description="Optional proxy server URL to access wplace")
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

    @classmethod
    def load(cls) -> GlobalConfig:
        with _global_lock:
            if cls._cache is None:
                cls._cache = cls.model_validate(read_global_document(GLOBAL_CONFIG_FILE))
            return cls._cache

    def save(self, *, path: Path | None = None) -> None:
        target = GLOBAL_CONFIG_FILE if path is None else path
        candidate = GlobalConfig.model_validate(self.model_dump())
        with _global_lock:
            write_document(target, {"$schema": GLOBAL_SCHEMA_FILE.name} | candidate.model_dump())
            if target == GLOBAL_CONFIG_FILE:
                GlobalConfig._cache = candidate
                get_log_level.cache_clear()
                proxy_settings.cache_clear()


class UsersConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    _cache: ClassVar[UsersConfig | None] = None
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
                cls._cache = cls.model_validate(read_users_document(USERS_CONFIG_FILE, startup=startup))
            return cls._cache

    def save(self, *, path: Path | None = None, _migration_document: dict[str, Any] | None = None) -> None:
        target = USERS_CONFIG_FILE if path is None else path
        with users_lock:
            document = _migration_document
            if document is None:
                document = {"$schema": USERS_SCHEMA_FILE.name} | self.model_dump()
            candidate = UsersConfig.model_validate(document)
            write_document(target, document)
            if target == USERS_CONFIG_FILE:
                UsersConfig._cache = candidate

    @classmethod
    def update_credentials(
        cls, identifier: str, credentials: WplaceCredentials, *, expected: WplaceCredentials
    ) -> bool:
        # A running painter may outlive edits, deletion or a rename in the GUI.
        with users_lock:
            try:
                document = read_document(USERS_CONFIG_FILE)
            except FileNotFoundError:
                return False
            latest = cls.model_validate(document)
            for index, user in enumerate(latest.users):
                if user.identifier == identifier and user.credentials == expected:
                    document["users"][index]["credentials"].update(credentials.model_dump())
                    latest.save(_migration_document=document)
                    return True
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
                    config.save(path=path, _migration_document=document)
            except OSError, TemplateSaveError:
                logger.opt(exception=True).warning("Template migration failed; config_file={!s}", path)
                # The replacement may have succeeded before reporting an error.
                return read_document(path)
        if startup and config.users:
            referenced = {user.template.file_id for user in config.users}
            if all(is_template_id(name) for name in referenced):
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
        raise ConfigParseFailed(f"Failed to load {GLOBAL_CONFIG_FILE}") from exc
    try:
        return UsersConfig.load(startup=startup)
    except (OSError, ValueError, TypeError) as exc:
        raise ConfigParseFailed(f"Failed to load {USERS_CONFIG_FILE}") from exc


def ensure_config_ready() -> None:
    cfg = load_runtime_config()
    if len(cfg.users) == 0:
        raise NoUsersConfigured("No users configured")

    for user in cfg.users:
        tp = user.template
        if not tp.file_id or not tp.file.is_file() or tp.file.stat().st_size == 0:
            raise UserTemplateInvalid(f"Template image is missing or invalid for user: {user.identifier}")
