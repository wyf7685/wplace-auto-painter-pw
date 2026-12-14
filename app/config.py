from contextlib import contextmanager, suppress
from dataclasses import dataclass
from threading import RLock
from typing import Any, ClassVar, Literal
lazy import errno
lazy import json
lazy import os
lazy import tempfile
lazy from collections import Counter
lazy from collections.abc import Generator
lazy from pathlib import Path
lazy from urllib.parse import urlsplit
lazy from uuid import UUID, uuid4

import pydantic as pd
lazy from bot7685_ext.wplace import template_dimensions

from app.schemas import UserConfig, WplaceCredentials, _Model
lazy from app.browser import proxy_settings
lazy from app.const import GLOBAL_CONFIG_FILE, GLOBAL_SCHEMA_FILE, TEMPLATES_DIR, USERS_CONFIG_FILE, USERS_SCHEMA_FILE
lazy from app.exception import ConfigParseFailed, NoUsersConfigured, UserTemplateInvalid
lazy from app.log import get_log_level, logger

users_lock, _global_lock, MAX_TEMPLATE_FILE_BYTES = RLock(), RLock(), 32 * 1024 * 1024
_SCHEMES = frozenset({"http", "https", "socks", "socks4", "socks4a", "socks5", "socks5h"})


def read_document(path: Path) -> dict[str, Any]:
    if not isinstance(doc := json.loads(path.read_text(encoding="utf-8")), dict):
        raise TypeError("Configuration root must be an object")
    return doc


def write_temp_bytes(directory: Path, *, prefix: str, suffix: str, data: bytes, fsync: bool = False) -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=directory)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as s:
            fd = -1
            s.write(data)
            s.flush()
            if fsync:
                os.fsync(s.fileno())
    except Exception:
        if fd >= 0:
            os.close(fd)
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    return tmp


def write_document(target: Path, document: dict[str, Any]) -> None:
    def enc(o: Any) -> str:
        if isinstance(o, pd.SecretStr):
            return o.get_secret_value()
        raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")

    raw = json.dumps(document, indent=2, ensure_ascii=False, default=enc).encode("utf-8")
    tmp = write_temp_bytes(target.parent, prefix=f".{target.name}.", suffix=".tmp", data=raw, fsync=True)
    try:
        tmp.replace(target)
    except Exception:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def migrate_legacy_config() -> None:
    if not (legacy := GLOBAL_CONFIG_FILE.with_name("config.json")).exists():
        return
    if os.name != "nt":
        with suppress(OSError):
            legacy.chmod(0o600)
    ng, nu = not GLOBAL_CONFIG_FILE.exists(), not USERS_CONFIG_FILE.exists()
    if ng or nu:
        users = (doc := read_document(legacy)).pop("users", [])
        if ng:
            write_document(GLOBAL_CONFIG_FILE, doc | {"$schema": GLOBAL_SCHEMA_FILE.name})
        if nu:
            write_document(USERS_CONFIG_FILE, {"$schema": USERS_SCHEMA_FILE.name, "users": users})


def is_template_id(name: str) -> bool:
    with suppress(ValueError):
        return (p := UUID(name)).version == 4 and str(p) == name
    return False


def prune_orphan_templates(directory: Path, referenced: set[str]) -> None:
    if not directory.is_dir(follow_symlinks=False) or directory.is_junction():
        return
    try:
        live = {(directory / f"{n}.png").resolve(strict=True) for n in referenced}
        for p in directory.resolve(strict=True).iterdir():
            if p not in live and p.suffix == ".png" and is_template_id(p.stem) and p.is_file(follow_symlinks=False):
                try:
                    p.unlink(missing_ok=True)
                except OSError as exc:
                    logger.opt(exception=exc).warning("Cannot remove orphan template; path={!s}", p)
    except OSError as exc:
        logger.opt(exception=exc).warning("Cannot scan orphan templates; directory={!s}", directory)


def read_image(path: Path) -> bytes:
    if not path.is_file() or path.stat().st_size > MAX_TEMPLATE_FILE_BYTES:
        raise OSError(f"Invalid or oversized template file: {path}")
    return path.read_bytes()


def image_dimensions(data: bytes) -> tuple[int, int] | None:
    with suppress(Exception):
        return wh if (wh := template_dimensions(data))[0] > 0 and wh[1] > 0 else None
    return None


@dataclass(frozen=True, slots=True)
class TemplatePlan:
    target: Path
    import_user_key: str
    data: bytes

    @classmethod
    def from_content(cls, directory: Path, user_key: str, data: bytes) -> TemplatePlan:
        return cls(directory / f"{uuid4()}.png", user_key, data)


@dataclass(slots=True)
class _Change:
    plan: TemplatePlan
    stage: Path
    attempted: bool = False
    fallback_id: tuple[int, int] | None = None


class TemplateSaveError(Exception):
    def __init__(self, template: TemplatePlan, error: Exception) -> None:
        super().__init__(str(error))
        self.template, self.error = template, error


class TemplateTransaction:
    def __init__(self, directory: Path) -> None:
        self.directory, self.rollback_errors = directory, list[str]()

    @contextmanager
    def publish(self, templates: tuple[TemplatePlan, ...], config_file: Path) -> Generator[None]:
        def file_id(p: Path) -> tuple[int, int] | None:
            with suppress(FileNotFoundError):
                return (st := p.lstat()).st_dev, st.st_ino
            return None

        def cleanup() -> None:
            for ch in changes:
                with suppress(OSError):
                    ch.stage.unlink(missing_ok=True)

        orig, changes, created = file_id(config_file), list[_Change](), list[Path]()
        try:
            if templates:
                cur = templates[0]
                try:
                    created = [p for p in (self.directory, *self.directory.parents) if not p.exists()]
                    self.directory.mkdir(parents=True, exist_ok=True)
                    for cur in templates:
                        st = write_temp_bytes(self.directory, prefix=".template.", suffix=".stage", data=cur.data)
                        changes.append(_Change(cur, st))
                except Exception as exc:
                    raise TemplateSaveError(cur, exc) from exc
            for ch in changes:
                tgt, ch.attempted = ch.plan.target, True
                try:
                    try:
                        os.link(ch.stage, tgt)
                    except OSError as exc:
                        no_link = exc.errno in {errno.ENOTSUP, errno.ENOSYS, errno.EPERM}
                        if not no_link and getattr(exc, "winerror", 0) not in {1, 50}:
                            raise
                        if os.name == "nt":
                            ch.fallback_id = file_id(ch.stage)
                            ch.stage.rename(tgt)
                        else:
                            with tgt.open("xb") as s:
                                ch.fallback_id = (st := os.fstat(s.fileno())).st_dev, st.st_ino
                                s.write(ch.plan.data)
                except Exception as exc:
                    ch.attempted = not isinstance(exc, FileExistsError)
                    raise TemplateSaveError(ch.plan, exc) from exc
            yield
        except Exception:
            unchanged = False
            with suppress(OSError):
                unchanged = (orig is None or orig[1] != 0) and file_id(config_file) == orig
            if unchanged:
                errs: list[str] = []
                for ch in reversed(changes):
                    if not ch.attempted:
                        continue
                    t, f = ch.plan.target, ch.fallback_id
                    try:
                        if not t.is_symlink() and t.samefile(ch.stage) if f is None else f[1] != 0 and file_id(t) == f:
                            t.unlink()
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        errs.append(f"{t.name}: {exc}")
                        logger.opt(exception=exc).error("Configuration save rollback failed; target={!s}", t)
                cleanup()
                for d in created:
                    with suppress(OSError):
                        d.rmdir()
                self.rollback_errors = errs
            raise
        finally:
            cleanup()


class GlobalConfig(_Model):
    _cache: ClassVar[GlobalConfig | None] = None
    browser: Literal["chromium", "firefox", "webkit", "chrome", "msedge"] = "chromium"
    proxy: str | None = None
    log_level: Literal["TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "DEBUG"
    check_update: bool = True
    disable_notifications: bool = False
    language: Literal["zh_CN", "en_US"] = "zh_CN"

    @pd.field_validator("proxy")
    @classmethod
    def validate_proxy(cls, value: str | None) -> str | None:
        if value is None or not (c := value.strip()):
            return None
        if any(ord(ch) < 0x20 or ch.isspace() for ch in c):
            raise ValueError("invalid proxy URL")
        if "://" in c:
            p = urlsplit(c)
            try:
                port = p.port
            except ValueError as exc:
                raise ValueError("invalid proxy port") from exc
            bad = p.scheme.lower() not in _SCHEMES or not p.hostname or p.path not in {"", "/"} or p.query or p.fragment
            if bad or (port is not None and not 1 <= port <= 65535):
                raise ValueError("invalid proxy URL")
        return c

    @classmethod
    def load(cls) -> GlobalConfig:
        with _global_lock:
            cls._cache = cls._cache or cls.model_validate(read_global_document(GLOBAL_CONFIG_FILE))
            return cls._cache

    def save(self, *, path: Path | None = None) -> None:
        tgt = path or GLOBAL_CONFIG_FILE
        with _global_lock:
            write_document(tgt, {"$schema": GLOBAL_SCHEMA_FILE.name} | self.model_dump())
            if tgt == GLOBAL_CONFIG_FILE:
                GlobalConfig._cache = self.model_copy()
                get_log_level.cache_clear()
                proxy_settings.cache_clear()


class UsersConfig(_Model):
    _cache: ClassVar[tuple[UsersConfig, dict[str, Any]] | None] = None
    users: list[UserConfig] = pd.Field(default_factory=list)

    @pd.model_validator(mode="after")
    def validate_users(self) -> UsersConfig:
        if dups := {u for u, n in Counter(x.identifier for x in self.users).items() if n > 1}:
            raise ValueError(f"duplicate user identifier(s): {', '.join(sorted(dups))}")
        return self

    @classmethod
    def load(cls, *, startup: bool = False) -> UsersConfig:
        with users_lock:
            if cls._cache is None or startup:
                cls._cache = cls.model_validate(doc := read_users_document(USERS_CONFIG_FILE, startup=startup)), doc
            return cls._cache[0]

    def save(self, *, path: Path | None = None) -> None:
        with users_lock:
            self.commit_document(path or USERS_CONFIG_FILE, {"$schema": USERS_SCHEMA_FILE.name} | self.model_dump())

    def commit_document(self, path: Path, document: dict[str, Any]) -> None:
        write_document(path, document)
        if path == USERS_CONFIG_FILE:
            UsersConfig._cache = self, document

    @classmethod
    def committed_credentials(cls, path: Path) -> dict[str, WplaceCredentials]:
        with users_lock:
            c = cls._cache[0].users if path == USERS_CONFIG_FILE and cls._cache is not None else ()
            return {u.identifier: u.credentials for u in c}

    @classmethod
    def update_credentials(cls, ident: str, credentials: WplaceCredentials, *, expected: WplaceCredentials) -> bool:
        with users_lock:
            if cls._cache is None:
                cls.load()
            assert cls._cache is not None
            latest, doc = cls._cache
            for idx, user in enumerate(latest.users):
                if user.identifier == ident:
                    if user.credentials != expected:
                        return False
                    users, rows = latest.users.copy(), doc["users"].copy()
                    users[idx] = user.model_copy(update={"credentials": credentials.model_copy()})
                    rows[idx] = rows[idx] | {"credentials": rows[idx]["credentials"] | credentials.model_dump()}
                    latest.model_copy(update={"users": users}).commit_document(USERS_CONFIG_FILE, doc | {"users": rows})
                    return True
            return False


def _read_opt(path: Path) -> dict[str, Any] | None:
    with suppress(FileNotFoundError):
        return read_document(path)
    return None


def migration_complete() -> bool:
    with users_lock, _global_lock:
        try:
            gd, ud = _read_opt(GLOBAL_CONFIG_FILE), _read_opt(USERS_CONFIG_FILE)
            if (gd is None or ud is None) and GLOBAL_CONFIG_FILE.with_name("config.json").exists():
                return False
            if gd is not None:
                GlobalConfig.model_validate(gd)
            return ud is None or all(is_template_id(u.template.file_id) for u in UsersConfig.model_validate(ud).users)
        except OSError, TypeError, ValueError:
            return False


def read_global_document(path: Path) -> dict[str, Any]:
    with _global_lock:
        return _read_opt(path) or {}


def read_users_document(path: Path, templates_dir: Path | None = None, *, startup: bool = False) -> dict[str, Any]:
    with users_lock:
        if (doc := _read_opt(path)) is None or not isinstance(users := doc.get("users"), list):
            return {} if doc is None else doc
        tdir, legacy, changed = templates_dir or TEMPLATES_DIR, list[int](), False
        for idx, u in enumerate(users):
            if not (isinstance(u, dict) and isinstance(tpl := u.get("template"), dict)):
                continue
            if isinstance(fid := tpl.get("file_id"), str) and (n := fid.strip()) and not is_template_id(n):
                legacy.append(idx)
                if "alias" not in tpl:
                    tpl["alias"], changed = n, True
        if not (legacy or startup):
            return doc
        try:
            cfg = UsersConfig.model_validate(doc, extra="ignore")
        except ValueError:
            return doc
        imps: dict[str, TemplatePlan] = {}
        for idx in legacy:
            uc = cfg.users[idx]
            if (oid := uc.template.file_id) not in imps:
                try:
                    if image_dimensions(data := read_image(tdir / f"{oid}.png")) is None:
                        continue
                    imps[oid] = TemplatePlan.from_content(tdir, uc.identifier, data)
                except OSError as exc:
                    logger.opt(exception=exc).warning("Cannot migrate template; id={!r}", oid)
                    continue
            uc.template.file_id = users[idx]["template"]["file_id"] = imps[oid].target.stem
        if changed or imps:
            try:
                with TemplateTransaction(tdir).publish(tuple(imps.values()), path):
                    cfg.commit_document(path, doc)
            except OSError, TemplateSaveError:
                logger.opt(exception=True).warning("Template migration failed; file={!s}", path)
                return read_document(path)
        if startup and cfg.users and all(is_template_id(u.template.file_id) for u in cfg.users):
            refs = {u.template.file_id for u in cfg.users}
            if (leg_cfg := path.with_name("config.json")) != path and leg_cfg.exists():
                try:
                    leg = UsersConfig.model_validate(read_document(leg_cfg), extra="ignore")
                    refs.update(u.template.file_id for u in leg.users)
                except OSError, ValueError, TypeError:
                    logger.opt(exception=True).warning("Skipping template cleanup; file={!s}", leg_cfg)
                    return doc
            prune_orphan_templates(tdir, refs)
        return doc


def export_config_schema() -> None:
    for path, model in ((GLOBAL_SCHEMA_FILE, GlobalConfig), (USERS_SCHEMA_FILE, UsersConfig)):
        with suppress(OSError):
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
    if not (cfg := load_runtime_config()).users:
        raise NoUsersConfigured("No users configured")
    for u in cfg.users:
        if not u.template.file_id or not u.template.file.is_file() or u.template.file.stat().st_size == 0:
            raise UserTemplateInvalid(f"Template image is missing or invalid for user: {u.identifier}")
