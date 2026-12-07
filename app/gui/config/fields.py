from copy import deepcopy
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from types import NoneType
from typing import get_args

from bot7685_ext.wplace.consts import ALL_COLORS
lazy from pydantic import BaseModel

from app.config import Config
from app.schemas import TemplateConfig, UserConfig, WplaceCredentials, WplacePixelCoords

type FieldPath = tuple[str, ...]
type RawValue = str | int | float | bool | list[RawValue] | dict[str, RawValue] | None


class FieldGroup(StrEnum):
    """Rendered configuration group; declaration order drives form layout."""

    NETWORK = "network"
    APPLICATION = "application"
    NOTIFICATIONS = "notifications"
    ACCOUNT = "account"
    TEMPLATE = "template"
    PAINTING = "painting"
    PURCHASE = "purchase"


class FieldKind(StrEnum):
    """Raw/config codec selected for a field."""

    TEXT = "text"
    MULTILINE = "multiline"
    SOURCE = "source"
    ENUM = "enum"
    BOOL = "bool"
    INT = "int"
    OPTIONAL_INT = "optional_int"
    COORDS = "coords"
    AREA = "area"
    COLORS = "colors"
    PURCHASE = "purchase"


@dataclass(frozen=True, slots=True)
class FieldSpec:
    """One editable model leaf and its UI-facing raw/config codecs.

    ``default`` is an isolated raw-draft value. ``to_draft`` decodes the JSON/model
    representation without discarding malformed values; ``to_config`` encodes a
    draft value and raises ``ValueError`` for malformed user input.
    """

    path: FieldPath
    group: FieldGroup
    kind: FieldKind
    label_key: str
    help_key: str | None = None
    placeholder_key: str | None = None
    choices: tuple[str, ...] = ()
    choice_labels: tuple[str, ...] = ()
    persisted: bool = True
    nullable: bool = False
    trim: bool = True
    _default: RawValue = field(default=None, repr=False)

    @property
    def default(self) -> RawValue:
        return deepcopy(self._default)

    def to_draft(self, value: RawValue) -> RawValue:
        """Decode a persisted value to its editor-friendly raw representation."""
        return _to_draft(self, value)

    def to_config(self, raw: RawValue) -> RawValue:
        """Encode a raw draft value, rejecting invalid syntax without echoing it."""
        return _to_config(self, raw)


def _literal_values(model: type[BaseModel], field_name: str) -> tuple[str, ...]:
    return tuple(get_args(model.model_fields[field_name].annotation))


def _field_is_nullable(model: type[BaseModel], field_name: str) -> bool:
    return NoneType in get_args(model.model_fields[field_name].annotation)


def _union_model_literals(model: type[BaseModel], field_name: str, literal_field: str) -> tuple[str, ...]:
    annotation = model.model_fields[field_name].annotation
    variants = (item for item in get_args(annotation) if isinstance(item, type) and issubclass(item, BaseModel))
    return tuple(value for variant in variants for value in _literal_values(variant, literal_field))


def _coordinates_text(value: dict[str, RawValue]) -> str | None:
    names = ("tlx", "tly", "pxx", "pxy")
    if set(value) != set(names):
        return None
    numbers = tuple(value[name] for name in names)
    if any(not isinstance(number, int) or isinstance(number, bool) for number in numbers):
        return None
    return f"(Tl X: {numbers[0]}, Tl Y: {numbers[1]}, Px X: {numbers[2]}, Px Y: {numbers[3]})"


def _integer_draft(value: RawValue) -> RawValue:
    if value is None:
        return ""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return deepcopy(value)


def _purchase_draft(value: RawValue) -> RawValue:
    if value is None:
        return {"type": "none", "target_max": "", "retain_droplets": "0"}
    if not isinstance(value, dict):
        return deepcopy(value)

    mode = value.get("type")
    if not isinstance(mode, str) or mode not in {"none", "max_charges", "charges"}:
        return deepcopy(value)

    target = _integer_draft(value.get("target_max"))
    retain = _integer_draft(value.get("retain_droplets", 0))
    return {"type": mode, "target_max": target, "retain_droplets": retain}


_TEXT_KINDS = frozenset({FieldKind.TEXT, FieldKind.MULTILINE, FieldKind.SOURCE})


def _draft_value(kind: FieldKind, value: RawValue) -> RawValue:
    if kind in {FieldKind.INT, FieldKind.OPTIONAL_INT}:
        return _integer_draft(value)
    if kind == FieldKind.COORDS:
        if isinstance(value, dict):
            return _coordinates_text(value) or deepcopy(value)
        return deepcopy(value)
    if kind == FieldKind.AREA:
        if value is None:
            return ""
        if isinstance(value, (list, tuple)) and all(
            isinstance(item, (str, int, float, bool)) or item is None for item in value
        ):
            return ",".join("" if item is None else str(item) for item in value)
        return deepcopy(value)
    if kind == FieldKind.PURCHASE:
        return _purchase_draft(value)
    return deepcopy(value)


def _to_draft(spec: FieldSpec, value: RawValue) -> RawValue:
    if value is None and spec.nullable and spec.kind in _TEXT_KINDS:
        return ""
    return _draft_value(spec.kind, value)


def _model_draft_default(model: type[BaseModel], field_name: str, kind: FieldKind) -> RawValue:
    model_field = model.model_fields[field_name]
    value = model_field.get_default(call_default_factory=True)
    if value is None and _field_is_nullable(model, field_name) and kind in _TEXT_KINDS:
        return ""
    return _draft_value(kind, value)


def _require_text(raw: RawValue) -> str:
    if not isinstance(raw, str):
        raise TypeError("Expected text")
    return raw


def _parse_integer(raw: RawValue, *, optional: bool) -> int | None:
    text = _require_text(raw).strip()
    if not text and optional:
        return None
    if not text:
        raise ValueError("Expected an integer")
    try:
        return int(text)
    except ValueError:
        raise ValueError("Expected an integer") from None


def _parse_area(raw: RawValue) -> RawValue | None:
    text = _require_text(raw).strip()
    if not text:
        return None
    parts = [part.strip() for part in text.split(",")]
    if len(parts) != 4:
        raise ValueError("Expected x,y,w,h")
    try:
        return [int(part) for part in parts]
    except ValueError:
        raise ValueError("Expected x,y,w,h") from None


def _parse_purchase_integer(value: RawValue, *, optional: bool) -> int | None:
    if value is None and optional:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _parse_integer(value, optional=optional)
    raise ValueError("Expected an integer")


def _purchase_config(raw: RawValue) -> RawValue:
    if not isinstance(raw, dict):
        raise TypeError("Invalid purchase configuration")
    mode = raw.get("type")
    if mode == "none":
        return None
    if mode == "max_charges":
        target = _parse_purchase_integer(raw.get("target_max", ""), optional=True)
        retain = _parse_purchase_integer(raw.get("retain_droplets", ""), optional=False)
        return {"type": mode, "target_max": target, "retain_droplets": retain}
    if mode == "charges":
        retain = _parse_purchase_integer(raw.get("retain_droplets", ""), optional=False)
        return {"type": mode, "retain_droplets": retain}
    raise ValueError("Unknown purchase mode")


def _to_config(spec: FieldSpec, raw: RawValue) -> RawValue:
    match spec.kind:
        case FieldKind.TEXT | FieldKind.MULTILINE | FieldKind.SOURCE:
            text = _require_text(raw)
            if spec.trim:
                text = text.strip()
            if spec.nullable and not text:
                return None
            return text
        case FieldKind.ENUM:
            value = _require_text(raw)
            if value not in spec.choices:
                raise ValueError("Unknown option")
            return value
        case FieldKind.BOOL:
            if not isinstance(raw, bool):
                raise ValueError("Expected a boolean")  # noqa: TRY004
            return raw
        case FieldKind.INT | FieldKind.OPTIONAL_INT:
            return _parse_integer(raw, optional=spec.kind is FieldKind.OPTIONAL_INT)
        case FieldKind.COORDS:
            coords = WplacePixelCoords.parse(_require_text(raw))
            return asdict(coords)
        case FieldKind.AREA:
            return _parse_area(raw)
        case FieldKind.COLORS:
            if not isinstance(raw, list) or any(not isinstance(color, str) for color in raw):
                raise ValueError("Expected a list of color names")
            return deepcopy(raw)
        case FieldKind.PURCHASE:
            return _purchase_config(raw)
        case _:
            raise ValueError(f"Unsupported field kind: {spec.kind}")


_BROWSER_CHOICES = _literal_values(Config, "browser")
_LOG_LEVEL_CHOICES = _literal_values(Config, "log_level")
_LANGUAGE_CHOICES = _literal_values(Config, "language")
_PAINT_MODE_CHOICES = _literal_values(UserConfig, "paint_input_mode")
_PURCHASE_CHOICES = ("none", *_union_model_literals(UserConfig, "auto_purchase", "type"))
GLOBAL_FIELDS: tuple[FieldSpec, ...] = (
    FieldSpec(
        path=("browser",),
        group=FieldGroup.NETWORK,
        kind=FieldKind.ENUM,
        label_key="config.global.browser",
        choices=_BROWSER_CHOICES,
        choice_labels=tuple(f"config.choice.browser.{choice.lower()}" for choice in _BROWSER_CHOICES),
        _default="chromium",
    ),
    FieldSpec(
        path=("proxy",),
        group=FieldGroup.NETWORK,
        kind=FieldKind.TEXT,
        label_key="config.global.proxy",
        help_key="config.help.proxy",
        placeholder_key="config.placeholder.proxy",
        nullable=_field_is_nullable(Config, "proxy"),
        _default=_model_draft_default(Config, "proxy", FieldKind.TEXT),
    ),
    FieldSpec(
        path=("log_level",),
        group=FieldGroup.APPLICATION,
        kind=FieldKind.ENUM,
        label_key="config.global.log_level",
        choices=_LOG_LEVEL_CHOICES,
        choice_labels=tuple(f"config.choice.log_level.{choice.lower()}" for choice in _LOG_LEVEL_CHOICES),
        _default=_model_draft_default(Config, "log_level", FieldKind.ENUM),
    ),
    FieldSpec(
        path=("language",),
        group=FieldGroup.APPLICATION,
        kind=FieldKind.ENUM,
        label_key="config.global.language",
        choices=_LANGUAGE_CHOICES,
        choice_labels=tuple(f"language.{choice.lower()}" for choice in _LANGUAGE_CHOICES),
        _default=_model_draft_default(Config, "language", FieldKind.ENUM),
    ),
    FieldSpec(
        path=("check_update",),
        group=FieldGroup.NOTIFICATIONS,
        kind=FieldKind.BOOL,
        label_key="config.flag.check_update",
        help_key="config.flag.check_update.tooltip",
        _default=_model_draft_default(Config, "check_update", FieldKind.BOOL),
    ),
    FieldSpec(
        path=("disable_notifications",),
        group=FieldGroup.NOTIFICATIONS,
        kind=FieldKind.BOOL,
        label_key="config.flag.disable_notifications",
        help_key="config.flag.disable_notifications.tooltip",
        _default=_model_draft_default(Config, "disable_notifications", FieldKind.BOOL),
    ),
)

USER_FIELDS: tuple[FieldSpec, ...] = (
    FieldSpec(
        path=("identifier",),
        group=FieldGroup.ACCOUNT,
        kind=FieldKind.TEXT,
        label_key="config.field.identifier",
        placeholder_key="config.placeholder.identifier",
        _default="user-1",
    ),
    FieldSpec(
        path=("credentials", "token"),
        group=FieldGroup.ACCOUNT,
        kind=FieldKind.MULTILINE,
        label_key="config.field.token",
        placeholder_key="config.placeholder.token",
        _default="",
    ),
    FieldSpec(
        path=("credentials", "cf_clearance"),
        group=FieldGroup.ACCOUNT,
        kind=FieldKind.MULTILINE,
        label_key="config.field.cf_clearance",
        help_key="config.help.cf_clearance",
        placeholder_key="config.placeholder.cf_clearance",
        nullable=_field_is_nullable(WplaceCredentials, "cf_clearance"),
        _default=_model_draft_default(WplaceCredentials, "cf_clearance", FieldKind.MULTILINE),
    ),
    FieldSpec(
        path=("template", "file_id"),
        group=FieldGroup.TEMPLATE,
        kind=FieldKind.TEXT,
        label_key="config.field.template_file_id",
        help_key="config.help.template_file_id",
        placeholder_key="config.placeholder.file_id",
        _default="",
    ),
    FieldSpec(
        path=("template", "coords"),
        group=FieldGroup.TEMPLATE,
        kind=FieldKind.COORDS,
        label_key="config.field.template_coords",
        help_key="config.help.template_coords",
        placeholder_key="config.placeholder.coords",
        _default="(Tl X: 0, Tl Y: 0, Px X: 0, Px Y: 0)",
    ),
    FieldSpec(
        path=("_template_source",),
        group=FieldGroup.TEMPLATE,
        kind=FieldKind.SOURCE,
        label_key="config.field.template_source",
        help_key="config.help.template_source",
        placeholder_key="config.placeholder.template_source",
        nullable=True,
        persisted=False,
        _default="",
    ),
    FieldSpec(
        path=("selected_area",),
        group=FieldGroup.TEMPLATE,
        kind=FieldKind.AREA,
        label_key="config.field.selected_area",
        help_key="config.help.selected_area",
        placeholder_key="config.placeholder.selected_area",
        nullable=_field_is_nullable(UserConfig, "selected_area"),
        _default=_model_draft_default(UserConfig, "selected_area", FieldKind.AREA),
    ),
    FieldSpec(
        path=("preferred_colors",),
        group=FieldGroup.PAINTING,
        kind=FieldKind.COLORS,
        label_key="config.field.preferred_colors",
        help_key="config.help.preferred_colors",
        choices=tuple(str(color) for color in ALL_COLORS),
        choice_labels=tuple(str(color) for color in ALL_COLORS),
        _default=_model_draft_default(UserConfig, "preferred_colors", FieldKind.COLORS),
    ),
    FieldSpec(
        path=("paint_input_mode",),
        group=FieldGroup.PAINTING,
        kind=FieldKind.ENUM,
        label_key="config.field.paint_input_mode",
        help_key="config.help.paint_input_mode",
        choices=_PAINT_MODE_CHOICES,
        choice_labels=tuple(f"config.paint_input_mode.{choice}" for choice in _PAINT_MODE_CHOICES),
        _default=_model_draft_default(UserConfig, "paint_input_mode", FieldKind.ENUM),
    ),
    FieldSpec(
        path=("min_paint_charges",),
        group=FieldGroup.PAINTING,
        kind=FieldKind.INT,
        label_key="config.field.min_paint_charges",
        help_key="config.help.min_paint_charges",
        _default=_model_draft_default(UserConfig, "min_paint_charges", FieldKind.INT),
    ),
    FieldSpec(
        path=("max_paint_charges",),
        group=FieldGroup.PAINTING,
        kind=FieldKind.OPTIONAL_INT,
        label_key="config.field.max_paint_charges",
        help_key="config.help.max_paint_charges",
        nullable=_field_is_nullable(UserConfig, "max_paint_charges"),
        _default=_model_draft_default(UserConfig, "max_paint_charges", FieldKind.OPTIONAL_INT),
    ),
    FieldSpec(
        path=("auto_purchase",),
        group=FieldGroup.PURCHASE,
        kind=FieldKind.PURCHASE,
        label_key="config.field.auto_purchase",
        help_key="config.help.auto_purchase",
        choices=_PURCHASE_CHOICES,
        choice_labels=tuple(f"config.auto_purchase.{choice}" for choice in _PURCHASE_CHOICES),
        nullable=_field_is_nullable(UserConfig, "auto_purchase"),
        _default=_model_draft_default(UserConfig, "auto_purchase", FieldKind.PURCHASE),
    ),
)

GLOBAL_FIELD_BY_PATH = {spec.path: spec for spec in GLOBAL_FIELDS}
USER_FIELD_BY_PATH = {spec.path: spec for spec in USER_FIELDS}
FIELD_BY_PATH = GLOBAL_FIELD_BY_PATH | USER_FIELD_BY_PATH


def _assert_model_field_coverage() -> None:
    expected_globals = {(name,) for name in Config.model_fields if name != "users"}
    actual_globals = {spec.path for spec in GLOBAL_FIELDS if spec.persisted}

    expected_users: set[tuple[str, ...]] = {
        (name,) for name in UserConfig.model_fields if name not in {"credentials", "template"}
    }
    expected_users.update(("credentials", name) for name in WplaceCredentials.model_fields)
    expected_users.update(("template", name) for name in TemplateConfig.model_fields)
    actual_users = {spec.path for spec in USER_FIELDS if spec.persisted}

    if expected_globals != actual_globals or expected_users != actual_users:
        missing = (expected_globals - actual_globals) | (expected_users - actual_users)
        extra = (actual_globals - expected_globals) | (actual_users - expected_users)
        raise RuntimeError(f"config field registry mismatch: missing={sorted(missing)}, extra={sorted(extra)}")

    if {spec.path for spec in USER_FIELDS if not spec.persisted} != {("_template_source",)}:
        raise RuntimeError("_template_source must be the only non-persisted user field")
    if any(len(spec.choice_labels) != len(spec.choices) for spec in (*GLOBAL_FIELDS, *USER_FIELDS)):
        raise RuntimeError("config field choice labels must align with choices")
    all_specs = (*GLOBAL_FIELDS, *USER_FIELDS)
    if len({spec.path for spec in all_specs}) != len(all_specs):
        raise RuntimeError("config field paths must be unique")

    for spec in GLOBAL_FIELDS:
        if spec.nullable != _field_is_nullable(Config, spec.path[0]):
            raise RuntimeError(f"incorrect nullability metadata for {spec.path}")
    for spec in USER_FIELDS:
        if not spec.persisted:
            continue
        if len(spec.path) == 1:
            model, field_name = UserConfig, spec.path[0]
        elif spec.path[0] == "credentials":
            model, field_name = WplaceCredentials, spec.path[1]
        else:
            model, field_name = TemplateConfig, spec.path[1]
        if spec.nullable != _field_is_nullable(model, field_name):
            raise RuntimeError(f"incorrect nullability metadata for {spec.path}")


_assert_model_field_coverage()


def default_globals() -> dict[FieldPath, RawValue]:
    """Return an isolated mapping of global field paths to raw defaults."""
    return {spec.path: spec.default for spec in GLOBAL_FIELDS}


def default_user_fields(identifier: str = "user-1") -> dict[FieldPath, RawValue]:
    """Return isolated raw defaults for a user, optionally setting its identifier."""
    fields = {spec.path: spec.default for spec in USER_FIELDS}
    fields[("identifier",)] = identifier
    return fields
