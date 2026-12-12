from typing import Any, ClassVar, Literal
lazy import contextlib
lazy import json
lazy import os
lazy import tempfile
lazy from collections import Counter
lazy from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas import UserConfig
lazy from app.browser.manager import proxy_settings
lazy from app.const import CONFIG_FILE, CONFIG_SCHEMA_FILE, TEMPLATES_DIR
lazy from app.exception import ConfigNotFound, ConfigParseFailed, NoUsersConfigured, UserTemplateInvalid
lazy from app.log import get_log_level, logger
lazy from app.template_store import TemplatePlan, TemplateSaveError, TemplateTransaction, image_dimensions, read_image
lazy from app.utils.func import SecretStrEncoder


class Config(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    _cache: ClassVar[Config | None] = None

    users: list[UserConfig] = Field(description="List of user configurations")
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
            cls._cache = cls.model_validate(read_config_document(CONFIG_FILE), extra="ignore")
        return cls._cache

    @classmethod
    def settings(cls) -> Config:
        # Startup and logging must not trigger (or recursively re-enter) image migration.
        if cls._cache is not None:
            return cls._cache
        return cls.model_validate_json(CONFIG_FILE.read_bytes(), extra="ignore")

    def save(self, *, path: Path | None = None, _migration_document: dict[str, Any] | None = None) -> None:
        target = CONFIG_FILE if path is None else Path(path)
        # Migration must preserve unknown fields and the original credential representation.
        document = _migration_document
        if document is None:
            document = {"$schema": CONFIG_SCHEMA_FILE.relative_to(CONFIG_FILE.parent).as_posix()} | self.model_dump()
        contents = json.dumps(
            document,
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

        if _migration_document is not None and target != CONFIG_FILE:
            return
        Config._cache = self
        get_log_level.cache_clear()
        proxy_settings.cache_clear()


def read_config_document(path: Path, templates_dir: Path | None = None) -> dict[str, Any]:
    """Publish legacy images by content before switching the configuration references."""
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise TypeError("Configuration root must be an object")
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
        hashed = len(name) == 64 and all(char in "0123456789abcdef" for char in name)
        if not hashed:
            legacy.append(index)
        if "alias" not in template:
            template["alias"] = None if hashed else name
            changed = True

    if changed or legacy:
        try:
            config = Config.model_validate(document, extra="ignore")
        except ValueError:
            # The editor can repair incomplete drafts; never rewrite them on load.
            return document
        imports: dict[Path, TemplatePlan] = {}
        migrated: dict[str, str] = {}
        for index in legacy:
            user_config = config.users[index]
            old_id = user_config.template.file_id
            if old_id not in migrated:
                source = directory / f"{old_id}.png"
                try:
                    data = read_image(source)
                    plan = TemplatePlan.from_content(directory, user_config.identifier, data)
                    target = plan.target
                    if target not in imports:
                        if image_dimensions(data) is None:
                            continue
                        if target.exists(follow_symlinks=False):
                            if not plan.matches_target():
                                continue
                        else:
                            imports[target] = plan
                except OSError as exc:
                    logger.opt(exception=exc).warning("Cannot migrate template; source={!s}", source)
                    continue
                migrated[old_id] = target.stem
            user_config.template.file_id = migrated[old_id]
            users[index]["template"]["file_id"] = migrated[old_id]

        if changed or migrated:
            try:
                with TemplateTransaction(directory).publish(tuple(imports.values()), path):
                    config.save(path=path, _migration_document=document)
            except OSError, TemplateSaveError:
                logger.opt(exception=True).warning("Template migration failed; config_file={!s}", path)
                # The replacement may have succeeded before reporting an error.
                return json.loads(path.read_text(encoding="utf-8"))
    return document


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
