import re
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from enum import StrEnum, auto
from functools import reduce
from pathlib import Path
from typing import Any, Literal, NoReturn, get_args

from pydantic import BaseModel, TypeAdapter, ValidationError

import app.config as cfg_mod
from app import schemas
from app.config import GlobalConfig, TemplatePlan, TemplateSaveError, TemplateTransaction, UsersConfig, users_lock
from app.i18n import field_text_key, tr
from app.log import logger

type FieldPath = tuple[str, ...]
type RawValue = str | int | float | bool | list[RawValue] | dict[str, RawValue] | None
type Section = Literal["global", "users"]
type SaveIntent = Literal["global", "users", "all", "start"]
_COORDS_TA, _INT_RE = TypeAdapter(schemas.WplacePixelCoords), re.compile(r"-?[0-9]+")
_MISSING, _SCALAR = object(), (str, int, float, bool, type(None))
_ED_PATH: dict[FieldPath, FieldPath] = {("template", "file_id"): ("_template_source",)}
_EMPTY_K = {"identifier": "identifier_empty", "token": "token_empty", "file_id": "template_file_id_empty"}


class FieldKind(StrEnum):
    TEXT, MULTILINE, ENUM, BOOL, INT = auto(), auto(), auto(), auto(), auto()
    OPTIONAL_INT, COORDS, AREA, SOURCE, COLORS, PURCHASE = auto(), auto(), auto(), auto(), auto(), auto()


class FieldGroup(StrEnum):
    NETWORK, APPLICATION, NOTIFICATIONS = auto(), auto(), auto()
    ACCOUNT, TEMPLATE, PAINTING, PURCHASE = auto(), auto(), auto(), auto()


_K, _G, _TEXT_KINDS = FieldKind, FieldGroup, frozenset({FieldKind.TEXT, FieldKind.MULTILINE, FieldKind.SOURCE})


def _die(msg: str, exc: type[Exception] = ValueError) -> NoReturn:
    raise exc(msg)


@dataclass(frozen=True, slots=True)
class FieldSpec:
    path: FieldPath
    kind: FieldKind
    scope: Literal["global", "user"]
    default_value: RawValue = field(default=None, repr=False)
    choices: tuple[str, ...] = ()
    nullable: bool = False
    required: bool = False
    persisted: bool = True
    choice_labels = property(lambda s: tuple(f"config.choice.{s.path[-1]}.{c.lower()}" for c in s.choices))
    default = property(lambda s: deepcopy(s.default_value))
    label_key = property(lambda s: s.text_key("label"))
    help_key = property(lambda s: s.text_key("help"))
    placeholder_key = property(lambda s: s.text_key("placeholder"))

    def text_key(self, part: Literal["label", "help", "placeholder"], *child: str) -> str:
        return field_text_key((("users",) if self.scope == "user" else ()) + (*self.path, *child), part)

    @staticmethod
    def _int(raw: RawValue, *, opt: bool = False, fld: str = "") -> int | None:
        if fld and (type(raw) is int or (raw is None and opt)):
            return raw
        if isinstance(raw, str) and ((not (t := raw.strip()) and opt) or _INT_RE.fullmatch(t)):
            return int(t) if t else None
        msg = "Expected an integer" if fld or isinstance(raw, str) else "Expected integer text"
        raise ValueError(msg, (fld,)) if fld else (ValueError if isinstance(raw, str) else TypeError)(msg)

    def to_draft(self, v: RawValue) -> RawValue:
        k = self.kind
        if k in {_K.INT, _K.OPTIONAL_INT}:
            return "" if v is None else (str(v) if type(v) is int else deepcopy(v))
        if v is None and ((self.nullable and k in _TEXT_KINDS) or k == _K.AREA):
            return ""
        if k == _K.COORDS and isinstance(v, dict):
            with suppress(ValidationError):
                return _COORDS_TA.validate_python(v).to_blue_marble_str()
        if k == _K.AREA and isinstance(v, list | tuple) and all(isinstance(i, _SCALAR) for i in v):
            return ",".join("" if i is None else str(int(i) if type(i) is float and i.is_integer() else i) for i in v)
        if k == _K.PURCHASE and (v is None or (isinstance(v, dict) and v.get("type") in _P_CH)):
            m = _P_DEF if v is None else v
            return {"type": m["type"]} | {
                n: "" if (x := m.get(n, d)) is None else (str(x) if type(x) is int else deepcopy(x))
                for n, d in (("target_max", None), ("retain_droplets", 0))
            }
        return deepcopy(v)

    def to_config(self, raw: RawValue) -> RawValue:
        k = self.kind
        if k in _TEXT_KINDS | {_K.ENUM, _K.COORDS, _K.AREA}:
            if not isinstance(raw, str):
                return None if k in _TEXT_KINDS and raw is None and self.nullable else _die("Expected text", TypeError)
            t = raw.strip()
            if k in _TEXT_KINDS:
                return None if self.nullable and not t else t
            if k == _K.ENUM:
                return raw if raw in self.choices else _die("Unknown option")
            if k == _K.COORDS:
                return asdict(schemas.WplacePixelCoords.parse(raw))
            return None if not t else ([int(p) for p in t.split(",")] if t.count(",") == 3 else _die("Bad area"))
        if k == _K.BOOL:
            return raw if isinstance(raw, bool) else _die("Expected a boolean")
        if k in {_K.INT, _K.OPTIONAL_INT}:
            return self._int(raw, opt=k is _K.OPTIONAL_INT)
        if k == _K.COLORS:
            return list(raw) if isinstance(raw, list) and all(isinstance(c, str) for c in raw) else _die("Bad colors")
        if not isinstance(raw, dict):
            _die("Invalid purchase", TypeError)
        if (m := raw.get("type")) not in _P_CH:
            _die("Unknown purchase mode")
        ks = () if m == "none" else (("target_max", "retain_droplets") if m == "max_charges" else ("retain_droplets",))
        return None if not ks else {"type": m} | {n: self._int(raw.get(n, ""), opt=n[0] == "t", fld=n) for n in ks}


def _gs(n: str, k: FieldKind, d: RawValue = "", *, null: bool = False) -> FieldSpec:
    ch = get_args(GlobalConfig.model_fields[n].annotation) if k == _K.ENUM else ()
    return FieldSpec((n,), k, "global", d, ch, nullable=null)


def _us(*p: str, k: FieldKind = _K.TEXT, d: RawValue = "", ch: tuple[str, ...] = (), f: str = "") -> FieldSpec:
    ch = ch or (get_args(schemas.UserConfig.model_fields[p[0]].annotation) if k == _K.ENUM else ())
    return FieldSpec(p, k, "user", d, ch, "n" in f, "r" in f, "t" not in f)


_P_MS = (schemas.PurchaseMaxChargeConfig, schemas.PurchaseChargeConfig)
_P_CH = ("none", *(x for m in _P_MS for x in get_args(m.model_fields["type"].annotation)))
_P_DEF: dict[str, RawValue] = {"type": "none", "target_max": "", "retain_droplets": "0"}
GLOBAL_FIELD_GROUPS: dict[FieldGroup, tuple[FieldSpec, ...]] = {
    _G.NETWORK: (_gs("browser", _K.ENUM, "chromium"), _gs("proxy", _K.TEXT, null=True)),
    _G.APPLICATION: (_gs("log_level", _K.ENUM, "DEBUG"), _gs("language", _K.ENUM, "zh_CN")),
    _G.NOTIFICATIONS: (_gs("check_update", _K.BOOL, True), _gs("disable_notifications", _K.BOOL, False)),
}
USER_FIELD_GROUPS: dict[FieldGroup, tuple[FieldSpec, ...]] = {
    _G.ACCOUNT: (
        _us("identifier", d="user-1", f="r"),
        _us("credentials", "token", k=_K.MULTILINE, f="r"),
        _us("credentials", "cf_clearance", k=_K.MULTILINE, f="n"),
    ),
    _G.TEMPLATE: (
        _us("_template_source", k=_K.SOURCE, f="nt"),
        _us("template", "alias", f="n"),
        _us("template", "coords", k=_K.COORDS, d="(Tl X: 0, Tl Y: 0, Px X: 0, Px Y: 0)", f="r"),
        _us("selected_area", k=_K.AREA, f="n"),
    ),
    _G.PAINTING: (
        _us("preferred_colors", k=_K.COLORS, d=[]),
        _us("paint_input_mode", k=_K.ENUM, d="click"),
        _us("min_paint_charges", k=_K.INT, d="30"),
        _us("max_paint_charges", k=_K.OPTIONAL_INT, f="n"),
    ),
    _G.PURCHASE: (_us("auto_purchase", k=_K.PURCHASE, d=_P_DEF, ch=_P_CH, f="n"),),
}
GLOBAL_FIELD_BY_PATH = _GP = {s.path: s for specs in GLOBAL_FIELD_GROUPS.values() for s in specs}
USER_FIELD_BY_PATH = _UP = {s.path: s for specs in USER_FIELD_GROUPS.values() for s in specs}
_UP[("template", "file_id")] = _us("template", "file_id", f="r")


@dataclass(slots=True)
class UserDraft:
    key: str
    fields: dict[FieldPath, RawValue]

    def ident(self, idx: int) -> str:
        return v.strip() if isinstance(v := self.fields.get(("identifier",)), str) and v.strip() else f"user-{idx + 1}"


@dataclass(slots=True)
class SaveSnapshot:
    globals: dict[FieldPath, RawValue]
    users: list[UserDraft]


class ConfigEditSession:
    def __init__(self, raw: dict[str, RawValue] | None = None) -> None:
        cfg = {} if raw is None else (raw if isinstance(raw, dict) else _die("raw config must be a mapping", TypeError))
        self.replace_globals(cfg)
        self.replace_users(cfg)

    def _eq(self, a: Any, b: Any) -> bool:
        if isinstance(a, dict) and isinstance(b, dict):
            return a.keys() == b.keys() and all(self._eq(v, b[k]) for k, v in a.items())
        if isinstance(a, list) and isinstance(b, list):
            return len(a) == len(b) and all(self._eq(x, y) for x, y in zip(a, b, strict=True))
        return type(a) is type(b) and a == b

    def replace_globals(self, rc: dict[str, RawValue]) -> None:
        self.globals = {p: s.to_draft(rc[p[0]]) if s.persisted and p[0] in rc else s.default for p, s in _GP.items()}
        self._saved_globals = deepcopy(self.globals)

    def replace_users(self, rc: dict[str, RawValue]) -> None:
        if not isinstance(raw_list := rc.get("users", []), (list, tuple)):
            _die("raw config users must be a list", TypeError)
        users: list[UserDraft] = []
        for idx, ru in enumerate(raw_list, 1):
            if not isinstance(ru, dict):
                _die("each raw user must be a mapping", TypeError)
            f: dict[FieldPath, RawValue] = {}
            for p, s in _UP.items():
                v: Any = reduce(lambda d, k: d[k] if isinstance(d, dict) and k in d else _MISSING, p, ru)
                f[p] = ("" if s.required else s.default) if not s.persisted or v is _MISSING else s.to_draft(v)
            users.append(UserDraft(f"user-{idx}", f))
        self.users, self.selected_key = users, (users[0].key if users else None)
        self._next_num, self._saved_users = len(users) + 1, deepcopy(users)

    def get_user(self, key: str) -> UserDraft:
        return u if (u := next((x for x in self.users if x.key == key), None)) is not None else _die(key, KeyError)

    def set_value(self, user_key: str | None, path: FieldPath, value: RawValue) -> None:
        if path not in (_GP if user_key is None else _UP):
            raise KeyError(path)
        (self.globals if user_key is None else self.get_user(user_key).fields)[path] = deepcopy(value)

    def add_user(self) -> UserDraft:
        ks = {u.key for u in self.users}
        nk = next(i for i in range(self._next_num, self._next_num + len(ks) + 1) if f"user-{i}" not in ks)
        ids = {v.strip() for u in self.users if isinstance((v := u.fields.get(("identifier",))), str)}
        ni = next(i for i in range(1, len(ids) + 2) if f"user-{i}" not in ids)
        self._next_num, self.selected_key = nk + 1, (key := f"user-{nk}")
        self.users.append(u := UserDraft(key, {p: s.default for p, s in _UP.items()} | {("identifier",): f"user-{ni}"}))
        return u

    def remove_user(self, key: str) -> None:
        if (idx := next((i for i, u in enumerate(self.users) if u.key == key), None)) is None:
            raise KeyError(key)
        del self.users[idx]
        if self.selected_key == key or self.selected_key not in {u.key for u in self.users}:
            self.selected_key = self.users[min(idx, len(self.users) - 1)].key if self.users else None

    def snapshot(self, sections: tuple[str, ...] = ("global", "users")) -> SaveSnapshot:
        g = deepcopy(self.globals) if "global" in sections else {}
        return SaveSnapshot(g, deepcopy(self.users) if "users" in sections else [])

    def has_unsaved_changes(self) -> bool:
        return self.has_global_changes() or self.has_users_changes()

    def has_global_changes(self) -> bool:
        return not self._eq(self.globals, self._saved_globals)

    def has_users_changes(self) -> bool:
        return not self._eq([[u.key, u.fields] for u in self.users], [[u.key, u.fields] for u in self._saved_users])

    @staticmethod
    def sync_creds(users: list[UserDraft], latest: dict[str, schemas.WplaceCredentials]) -> None:
        for u in users:
            if isinstance(i := u.fields[("identifier",)], str) and (c := latest.get(i.strip())) is not None:
                for n, sec in (("token", c.token), ("cf_clearance", c.cf_clearance)):
                    u.fields[p] = _UP[p := ("credentials", n)].to_draft(sec.get_secret_value() if sec else None)

    def sync_credentials(self, latest: dict[str, schemas.WplaceCredentials]) -> None:
        self.sync_creds(self.users + self._saved_users, latest)

    def accept_saved_globals(self, snapshot: SaveSnapshot) -> None:
        self._saved_globals = snapshot.globals

    def accept_saved_users(self, snapshot: SaveSnapshot) -> None:
        for u, s in zip(self.users, snapshot.users, strict=True):
            for p in (("template", "file_id"), ("credentials", "token"), ("credentials", "cf_clearance")):
                u.fields[p] = s.fields[p]
            u.fields[("_template_source",)] = s.fields[("_template_source",)] = ""
        self._saved_users = snapshot.users


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    user_key: str | None
    path: FieldPath
    message: str
    code: Literal["identifier_duplicate"] | None = None


@dataclass(frozen=True, slots=True)
class ValidationResult[T]:
    config: T | None
    issues: tuple[ValidationIssue, ...]
    success = property(lambda s: s.config is not None and not s.issues)


def duplicate_identifier_issues(session: ConfigEditSession | SaveSnapshot) -> tuple[ValidationIssue, ...]:
    idents: dict[str, list[str]] = {}
    for u in session.users:
        if isinstance((v := u.fields.get(("identifier",))), str) and (ident := v.strip()):
            idents.setdefault(ident, []).append(u.key)
    k, out = "config.validation.identifier_duplicate", []
    for i, ks in ((i, ks) for i, ks in idents.items() if len(ks) > 1):
        out.extend(ValidationIssue(u, ("identifier",), tr(k, identifier=i), "identifier_duplicate") for u in ks)
    return tuple(out)


def _val_msg(s: FieldSpec | None, ident: str, p: FieldPath = (), raw: Any = _MISSING, m: str = "", et: str = "") -> str:
    if s is None:
        k, det = ("user_invalid", m) if ident else ("invalid_value", m.removeprefix("Value error, "))
        return tr(f"config.validation.{k}", identifier=ident, detail=det)
    low, empty = m.lower(), isinstance(raw, str) and not raw.strip()
    sub = s.kind == _K.PURCHASE and len(p) > len(s.path)
    id_ok = s.path != ("identifier",) or empty or "identifier cannot be empty" in low
    rules = (
        (id_ok and (empty or "empty" in low) and s.path[-1] in _EMPTY_K, _EMPTY_K.get(s.path[-1], "")),
        (bool(low and s.path == ("template", "file_id")), "template_file_id_invalid"),
        (s.kind == _K.COORDS, "template_coords_empty" if empty else "template_coords_invalid"),
        (s.kind == _K.AREA, f"selected_area_{'size' if 'width' in low else ('origin' if 'x/y' in low else 'format')}"),
        (et == "greater_than" and s.kind in {_K.INT, _K.OPTIONAL_INT}, "positive_integer"),
        (et == "value_error" and s.kind == _K.OPTIONAL_INT, "max_charges_too_low"),
        (sub, "nonnegative_integer" if et == "greater_than_equal" else "integer_required"),
    )
    k = next((key for cond, key in rules if cond), "invalid_value")
    fld = tr(s.text_key("label", p[-1]) if sub else s.label_key)
    return tr(f"config.validation.{k}", identifier=ident, field=fld, detail=tr(s.label_key))


def _validate[M: BaseModel](sess: ConfigEditSession | SaveSnapshot, model: type[M]) -> ValidationResult[M]:
    issues: list[ValidationIssue] = []
    failed: set[tuple[str | None, FieldPath]] = set()

    def decode(idx: int | None = None) -> dict[str, Any]:
        by_path, vals = (_GP, sess.globals) if idx is None else (_UP, sess.users[idx].fields)
        uk, ident = (None, "") if idx is None else (sess.users[idx].key, sess.users[idx].ident(idx))
        out: dict[str, Any] = {}
        for s in by_path.values():
            try:
                v = s.to_config(raw := vals.get(s.path, s.default))
            except (TypeError, ValueError) as err:
                p = (*s.path, *(err.args[1] if len(err.args) == 2 and isinstance(err.args[1], tuple) else ()))
                failed.add((uk, s.path))
                issues.append(ValidationIssue(uk, _ED_PATH.get(p, p), _val_msg(s, ident, p, raw)))
                v = f"__invalid_user_{idx + 1}__" if s.path == ("identifier",) and idx is not None else None
                if s.path not in {("identifier",), ("min_paint_charges",)}:
                    with suppress(TypeError, ValueError):
                        v = s.to_config(s.default)
            if s.persisted:
                reduce(lambda d, k: d.setdefault(k, {}), s.path[:-1], out)[s.path[-1]] = v
        return out

    dups = () if (is_g := model is GlobalConfig) else duplicate_identifier_issues(sess)
    payload: dict[str, Any] = decode() if is_g else {"users": [decode(i) for i in range(len(sess.users))]}
    issues.extend(dups)
    try:
        cfg: M | None = model.model_validate(payload)
    except ValidationError as err:
        cfg = None
        for it in err.errors(include_url=False, include_context=False, include_input=False):
            loc, m = tuple(it.get("loc", ())), str(it.get("msg") or tr("config.validation.invalid_value", detail=""))
            is_u = len(loc) >= 2 and loc[0] == "users" and isinstance(loc[1], int)
            if is_u and not 0 <= loc[1] < len(sess.users):
                continue
            uk, idx = (sess.users[loc[1]].key, loc[1]) if is_u else (None, 0)
            rel = tuple(map(str, loc[2:] if is_u else loc))
            s = next((x for x in (_UP if is_u else _GP).values() if rel[: len(x.path)] == x.path), None)
            is_p = s and s.kind == _K.PURCHASE and rel and rel[-1] in {"target_max", "retain_droplets"}
            p = (*s.path, rel[-1]) if is_p and s else (s.path if s else ())
            if (uk, s.path if s else p) in failed or (dups and not loc and "duplicate user identifier" in m.lower()):
                continue
            rv = payload["users"][idx].get("selected_area") if is_u and s and s.kind == _K.AREA else None
            msg = "x/y" if isinstance(rv, list) and len(rv) == 4 and (rv[0] < 0 or rv[1] < 0) else m
            txt = _val_msg(s, sess.users[idx].ident(idx) if is_u else "", p, m=msg, et=str(it.get("type", "")))
            issues.append(ValidationIssue(uk, _ED_PATH.get(p, p), txt))
    return ValidationResult(None if issues else cfg, tuple(issues))


def validate_globals(session: ConfigEditSession | SaveSnapshot) -> ValidationResult[GlobalConfig]:
    return _validate(session, GlobalConfig)


def validate_users(session: ConfigEditSession | SaveSnapshot) -> ValidationResult[UsersConfig]:
    return _validate(session, UsersConfig)


@dataclass(frozen=True, slots=True)
class SaveRequest:
    intent: SaveIntent
    write: tuple[Section, ...]
    runtime_active: bool

    @property
    def check(self) -> tuple[Section, ...]:
        return ("global", "users") if self.intent == "start" else self.write

    @classmethod
    def resolve(cls, session: ConfigEditSession, intent: SaveIntent, *, runtime_active: bool = False) -> SaveRequest:
        ch = (("global", session.has_global_changes()), ("users", session.has_users_changes()))
        w: tuple[Section, ...] = (intent,) if intent in ("global", "users") else tuple(s for s, d in ch if d)
        return cls(intent, w, runtime_active)


@dataclass(frozen=True)
class SaveResult:
    issues: tuple[ValidationIssue, ...] = ()
    saved_scopes: frozenset[Section] = frozenset()
    success = property(lambda s: not s.issues)
    error = property(lambda s: s.issues[0].message if s.issues else None)


def save_session(
    snapshot: SaveSnapshot, *, global_file: Path, users_file: Path, templates_dir: Path, request: SaveRequest
) -> SaveResult:
    issues: list[ValidationIssue] = []
    fb, scopes, g_cfg = (ValidationIssue(None, (), tr("config.save.validation_failed")),), set[Section](), None
    if "global" in request.check and (not (gr := validate_globals(snapshot)).success or (g_cfg := gr.config) is None):
        issues.extend(gr.issues or fb)

    def fail(exc: Exception, rb: list[str], f: Path) -> SaveResult:
        tpl, err = (exc.template, exc.error) if isinstance(exc, TemplateSaveError) else (None, exc)
        uk = tpl.import_user_key if tpl else None
        if isinstance(err, OSError):
            logger.opt(exception=err).error("Config save I/O failed; user_key={!r}, file={!s}", uk, f)
        pre = tr("config.save.partial") + " " if scopes else ""
        end = " " + tr("config.save.rollback_failed", detail="; ".join(rb)) if rb else ""
        msg = pre + tr("config.save.template_stage_failed" if tpl else "config.save.failed", detail=str(err)) + end
        return SaveResult((ValidationIssue(uk, ("_template_source",) if tpl else (), msg),), frozenset(scopes))

    if "users" in request.check:
        if request.intent == "start" and not snapshot.users:
            issues.append(ValidationIssue(None, (), tr("config.save.no_users")))
        with users_lock:
            if request.runtime_active:
                ConfigEditSession.sync_creds(snapshot.users, UsersConfig.committed_credentials(users_file))
            srcs, imps, dims, ui = {}, [], {}, []

            def load_tpl(path: Path, uk: str) -> bytes | None:
                try:
                    if sz := cfg_mod.image_dimensions(data := cfg_mod.read_image(path)):
                        dims[path] = sz
                        return data
                    ui.append(ValidationIssue(uk, ("_template_source",), tr("config.save.template_invalid")))
                except OSError as exc:
                    logger.opt(exception=exc).error("Failed to read template image; user_key={!r}, path={!s}", uk, path)
                    ui.append(ValidationIssue(uk, ("_template_source",), tr("config.save.template_read_failed")))
                return None

            for d in snapshot.users:
                if not isinstance(rs := d.fields.get(("_template_source",)), str) or not (src := rs.strip()):
                    continue
                if (data := srcs[p] if (p := Path(src)) in srcs else load_tpl(p, d.key)) is None:
                    continue
                srcs[p], plan = data, TemplatePlan.from_content(templates_dir, d.key, data)
                if plan.target.exists(follow_symlinks=False) or plan.target in dims:
                    ui.append(ValidationIssue(d.key, ("_template_source",), tr("config.save.template_import_conflict")))
                else:
                    imps.append(plan)
                    dims[plan.target], d.fields[("template", "file_id")] = dims[p], plan.target.stem
            if ui:
                return SaveResult((*issues, *ui))
            if not (ur := validate_users(snapshot)).success or ur.config is None:
                return SaveResult((*issues, *(ur.issues or fb)))
            for d, u in zip(snapshot.users, ur.config.users, strict=True):
                if (tgt := templates_dir / f"{u.template.file_id}.png") in dims or load_tpl(tgt, d.key) is not None:
                    w, h = dims[tgt]
                    if u.selected_area and (u.selected_area[0] >= w or u.selected_area[1] >= h):
                        m = tr("config.save.selected_area_no_overlap", width=w, height=h)
                        ui.append(ValidationIssue(d.key, ("selected_area",), m))
            if ui:
                return SaveResult((*issues, *ui))
            if "users" in request.write and not issues:
                tx = TemplateTransaction(templates_dir)
                try:
                    with tx.publish(tuple(imps), users_file):
                        ur.config.save(path=users_file)
                except Exception as exc:
                    return fail(exc, tx.rollback_errors, users_file)
                scopes.add("users")
    if not issues and "global" in request.write and g_cfg is not None:
        try:
            g_cfg.save(path=global_file)
        except Exception as exc:
            return fail(exc, [], global_file)
        scopes.add("global")
    return SaveResult(tuple(issues), frozenset(scopes))
