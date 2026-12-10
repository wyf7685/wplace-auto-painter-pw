from dataclasses import dataclass
from enum import StrEnum

type FieldPath = tuple[str, ...]
type RawValue = str | int | float | bool | list[RawValue] | dict[str, RawValue] | None

DRAFT_DEFAULT_UNSET = sentinel("DRAFT_DEFAULT_UNSET")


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
class FieldMetadata:
    kind: FieldKind | None = None
    draft_default: RawValue | DRAFT_DEFAULT_UNSET = DRAFT_DEFAULT_UNSET
    choices: tuple[str, ...] = ()
    trim: bool = True
