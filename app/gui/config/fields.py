from annotationlib import Format
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from types import NoneType
from typing import TYPE_CHECKING, Literal, LiteralString, TypeAliasType, get_args, overload

from bot7685_ext.wplace.consts import ALL_COLORS, ColorName
lazy from pydantic import BaseModel, SecretStr
lazy from pydantic.fields import FieldInfo

from app.config import Config
from app.i18n import field_text_key
from app.schemas import UserConfig
lazy from app.schemas import TemplateConfig, WplaceCredentials, WplacePixelCoords
lazy from app.schemas.user import PurchaseConfig

from .field_proxy import model_proxy, retrieve_field

type FieldPath = tuple[str, ...]
type RawValue = str | int | float | bool | list[RawValue] | dict[str, RawValue] | None


class FieldValueError(ValueError):
    """Retain the relative field path when decoding a composite draft fails."""

    def __init__(self, path: FieldPath, message: str) -> None:
        super().__init__(message)
        self.path = path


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

    ``choices`` contains model values; ``choice_labels`` contains display translation
    keys in the same order. Translation keys must never be serialized as values.

    ``default`` is an isolated raw-draft value. ``to_draft`` decodes the JSON/model
    representation without discarding malformed values; ``to_config`` encodes a
    draft value and raises ``ValueError`` for malformed user input.
    """

    path: FieldPath
    group: FieldGroup
    kind: FieldKind
    scope: Literal["global", "user"]
    choices: tuple[str, ...] = ()
    choice_labels: tuple[str, ...] = ()
    persisted: bool = True
    nullable: bool = False
    required: bool = False
    trim: bool = True
    _default: RawValue = field(default=None, repr=False)

    @property
    def translation_path(self) -> FieldPath:
        return ("users", *self.path) if self.scope == "user" else self.path

    def text_key(self, part: Literal["label", "help", "placeholder"], *child_path: str) -> str:
        return field_text_key((*self.translation_path, *child_path), part)

    @property
    def label_key(self) -> str:
        return self.text_key("label")

    @property
    def help_key(self) -> str:
        return self.text_key("help")

    @property
    def placeholder_key(self) -> str:
        return self.text_key("placeholder")

    @property
    def default(self) -> RawValue:
        return deepcopy(self._default)

    def to_draft(self, value: RawValue) -> RawValue:
        """Decode a persisted value to its editor-friendly raw representation."""
        return _to_draft(self, value)

    def to_config(self, raw: RawValue) -> RawValue:
        """Encode a raw draft value, rejecting invalid syntax without echoing it."""
        return _to_config(self, raw)


def _field_is_nullable(info: FieldInfo) -> bool:
    return NoneType in get_args(info.annotation)


def _union_model_literals(info: FieldInfo, literal_field: str) -> tuple[str, ...]:
    pending: list[object] = [info.annotation]
    values: list[str] = []
    while pending:
        annotation = pending.pop()
        if isinstance(annotation, TypeAliasType):
            pending.append(annotation.evaluate_value(Format.VALUE))
        elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
            values.extend(get_args(annotation.model_fields[literal_field].annotation))
        else:
            pending.extend(reversed(get_args(annotation)))
    return tuple(values)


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


def _model_draft_default(info: FieldInfo, kind: FieldKind) -> RawValue:
    if info.is_required():
        raise ValueError("Required model fields need an explicit draft default")
    value = info.get_default(call_default_factory=True)
    if value is None and _field_is_nullable(info) and kind in _TEXT_KINDS:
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
    if mode in ("max_charges", "charges"):
        values: dict[str, RawValue] = {"type": mode}
        names = ("target_max", "retain_droplets") if mode == "max_charges" else ("retain_droplets",)
        for name in names:
            try:
                value = _parse_purchase_integer(raw.get(name, ""), optional=name == "target_max")
            except TypeError, ValueError:
                raise FieldValueError((name,), "Expected an integer") from None
            values[name] = value
        return values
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


_GENERATED = sentinel("generated")

if TYPE_CHECKING:

    @overload
    def _model_field(
        selector: LiteralString,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.ENUM],
        default: LiteralString | None = None,
    ) -> FieldSpec: ...
    @overload
    def _model_field(
        selector: str | None,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.TEXT],
        default: str | None = None,
    ) -> FieldSpec: ...
    @overload
    def _model_field(
        selector: SecretStr | None,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.MULTILINE],
        default: str | None = None,
    ) -> FieldSpec: ...
    @overload
    def _model_field(
        selector: bool,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.BOOL],
        default: bool | None = None,
    ) -> FieldSpec: ...
    @overload
    def _model_field(
        selector: int | None,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.INT, FieldKind.OPTIONAL_INT],
        default: int | None = None,
    ) -> FieldSpec: ...
    @overload
    def _model_field(
        selector: WplacePixelCoords,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.COORDS],
        default: str | None = None,
    ) -> FieldSpec: ...
    @overload
    def _model_field(
        selector: tuple[int, int, int, int] | None,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.AREA],
    ) -> FieldSpec: ...
    @overload
    def _model_field(
        selector: list[ColorName],
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.COLORS],
        choices: tuple[str, ...] = (),
    ) -> FieldSpec: ...
    @overload
    def _model_field(
        selector: PurchaseConfig | None,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.PURCHASE],
    ) -> FieldSpec: ...


def _model_field(
    selector: object,
    *,
    group: FieldGroup,
    kind: FieldKind,
    default: RawValue = None,
    choices: tuple[str, ...] = (),
) -> FieldSpec:
    reference = retrieve_field(selector)
    if reference.model is Config:
        scope = "global"
    elif reference.model is UserConfig:
        scope = "user"
    else:
        raise ValueError("Config fields must be selected from Config or UserConfig")
    choice_labels = choices
    if kind in {FieldKind.ENUM, FieldKind.PURCHASE}:
        if kind == FieldKind.ENUM:
            choices = get_args(reference.info.annotation)
        else:
            choices = ("none", *_union_model_literals(reference.info, "type"))
        choice_labels = tuple(f"config.choice.{reference.path[-1]}.{choice.lower()}" for choice in choices)
    return FieldSpec(
        path=reference.path,
        scope=scope,
        group=group,
        kind=kind,
        choices=choices,
        choice_labels=choice_labels,
        nullable=_field_is_nullable(reference.info),
        required=reference.info.is_required(),
        _default=_model_draft_default(reference.info, kind) if default is None else default,
    )


_CONFIG = model_proxy(Config)
_USER = model_proxy(UserConfig)
GLOBAL_FIELDS: tuple[FieldSpec, ...] = (
    _model_field(
        _CONFIG.browser,
        group=FieldGroup.NETWORK,
        kind=FieldKind.ENUM,
    ),
    _model_field(
        _CONFIG.proxy,
        group=FieldGroup.NETWORK,
        kind=FieldKind.TEXT,
    ),
    _model_field(
        _CONFIG.log_level,
        group=FieldGroup.APPLICATION,
        kind=FieldKind.ENUM,
    ),
    _model_field(
        _CONFIG.language,
        group=FieldGroup.APPLICATION,
        kind=FieldKind.ENUM,
    ),
    _model_field(
        _CONFIG.check_update,
        group=FieldGroup.NOTIFICATIONS,
        kind=FieldKind.BOOL,
    ),
    _model_field(
        _CONFIG.disable_notifications,
        group=FieldGroup.NOTIFICATIONS,
        kind=FieldKind.BOOL,
    ),
)

USER_FIELDS: tuple[FieldSpec, ...] = (
    _model_field(
        _USER.identifier,
        group=FieldGroup.ACCOUNT,
        kind=FieldKind.TEXT,
        default="user-1",
    ),
    _model_field(
        _USER.credentials.token,
        group=FieldGroup.ACCOUNT,
        kind=FieldKind.MULTILINE,
        default="",
    ),
    _model_field(
        _USER.credentials.cf_clearance,
        group=FieldGroup.ACCOUNT,
        kind=FieldKind.MULTILINE,
    ),
    _model_field(
        _USER.template.file_id,
        group=FieldGroup.TEMPLATE,
        kind=FieldKind.TEXT,
        default="",
    ),
    _model_field(
        _USER.template.coords,
        group=FieldGroup.TEMPLATE,
        kind=FieldKind.COORDS,
        default="(Tl X: 0, Tl Y: 0, Px X: 0, Px Y: 0)",
    ),
    FieldSpec(
        path=("_template_source",),
        scope="user",
        group=FieldGroup.TEMPLATE,
        kind=FieldKind.SOURCE,
        nullable=True,
        persisted=False,
        _default="",
    ),
    _model_field(
        _USER.selected_area,
        group=FieldGroup.TEMPLATE,
        kind=FieldKind.AREA,
    ),
    _model_field(
        _USER.preferred_colors,
        group=FieldGroup.PAINTING,
        kind=FieldKind.COLORS,
        choices=tuple(str(color) for color in ALL_COLORS),
    ),
    _model_field(
        _USER.paint_input_mode,
        group=FieldGroup.PAINTING,
        kind=FieldKind.ENUM,
    ),
    _model_field(
        _USER.min_paint_charges,
        group=FieldGroup.PAINTING,
        kind=FieldKind.INT,
    ),
    _model_field(
        _USER.max_paint_charges,
        group=FieldGroup.PAINTING,
        kind=FieldKind.OPTIONAL_INT,
    ),
    _model_field(
        _USER.auto_purchase,
        group=FieldGroup.PURCHASE,
        kind=FieldKind.PURCHASE,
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


_assert_model_field_coverage()


def default_globals() -> dict[FieldPath, RawValue]:
    """Return an isolated mapping of global field paths to raw defaults."""
    return {spec.path: spec.default for spec in GLOBAL_FIELDS}


def default_user_fields(identifier: str = "user-1") -> dict[FieldPath, RawValue]:
    """Return isolated raw defaults for a user, optionally setting its identifier."""
    fields = {spec.path: spec.default for spec in USER_FIELDS}
    fields[("identifier",)] = identifier
    return fields
