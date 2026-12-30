import dataclasses
from copy import deepcopy
from typing import LiteralString

from pydantic import TypeAdapter, ValidationError

from app.i18n import TranslatableEnum
from app.schemas import WplacePixelCoords
from app.schemas.fields import FieldKind, RawValue

lazy from .spec import FieldSpec

COORDS_ADAPTER = TypeAdapter(WplacePixelCoords)


class PurchaseValueError(ValueError):
    """Keep decoded siblings for range checks when another input is malformed."""

    def __init__(self, fields: list[LiteralString], decoded: dict[str, RawValue]) -> None:
        super().__init__("Expected an integer")
        self.fields = fields
        self.decoded = decoded


def _coordinates_text(value: dict[str, RawValue]) -> str | None:
    try:
        coords = COORDS_ADAPTER.validate_python(value)
    except ValidationError:
        return None
    return coords.to_blue_marble_str()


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


TEXT_KINDS = frozenset({FieldKind.TEXT, FieldKind.MULTILINE, FieldKind.SOURCE})


def draft_value(kind: FieldKind, value: RawValue) -> RawValue:
    if kind is FieldKind.ENUM and isinstance(value, TranslatableEnum):
        return value.value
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
            return ",".join(_area_component(item) for item in value)
        return deepcopy(value)
    if kind == FieldKind.PURCHASE:
        return _purchase_draft(value)
    return deepcopy(value)


def _area_component(value: RawValue) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value)


def to_draft(spec: FieldSpec, value: RawValue) -> RawValue:
    if value is None and spec.nullable and spec.kind in TEXT_KINDS:
        return ""
    return draft_value(spec.kind, value)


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
        invalid: list[LiteralString] = []
        for name in names:
            try:
                values[name] = _parse_purchase_integer(raw.get(name, ""), optional=name == "target_max")
            except TypeError, ValueError:
                invalid.append(name)
        if invalid:
            raise PurchaseValueError(invalid, values)
        return values
    raise ValueError("Unknown purchase mode")


def to_config(spec: FieldSpec, raw: RawValue) -> RawValue:
    match spec.kind:
        case FieldKind.TEXT | FieldKind.MULTILINE | FieldKind.SOURCE:
            if raw is None and spec.nullable:
                return None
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
            return dataclasses.asdict(coords)
        case FieldKind.AREA:
            return _parse_area(raw)
        case FieldKind.COLORS:
            if not isinstance(raw, list):
                raise ValueError("Expected a list of color names")  # noqa: TRY004
            # Delegate item validation to the model to retain each invalid index.
            return raw
        case FieldKind.PURCHASE:
            return _purchase_config(raw)
        case _:
            raise ValueError(f"Unsupported field kind: {spec.kind}")
