from annotationlib import Format
from types import NoneType
from typing import TYPE_CHECKING, Literal, LiteralString, TypeAliasType, get_args, overload

lazy from bot7685_ext.wplace.consts import ColorName
lazy from pydantic import BaseModel, SecretStr
lazy from pydantic.fields import FieldInfo

from app.config import Config
from app.schemas import UserConfig
lazy from app.schemas import PurchaseConfig, WplacePixelCoords

from .codecs import TEXT_KINDS, draft_value
from .proxy import retrieve_field
from .spec import FieldSpec
from .types import FieldGroup, FieldKind, RawValue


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


def _model_draft_default(info: FieldInfo, kind: FieldKind) -> RawValue:
    if info.is_required():
        raise ValueError("Required model fields need an explicit draft default")
    value = info.get_default(call_default_factory=True)
    if value is None and _field_is_nullable(info) and kind in TEXT_KINDS:
        return ""
    return draft_value(kind, value)


if TYPE_CHECKING:

    @overload
    def model_field[S: LiteralString](
        selector: S,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.ENUM],
        default: S | None = None,
    ) -> FieldSpec: ...
    @overload
    def model_field(
        selector: str | None,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.TEXT],
        default: str | None = None,
    ) -> FieldSpec: ...
    @overload
    def model_field(
        selector: SecretStr | None,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.MULTILINE],
        default: str | None = None,
    ) -> FieldSpec: ...
    @overload
    def model_field(
        selector: bool,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.BOOL],
        default: bool | None = None,
    ) -> FieldSpec: ...
    @overload
    def model_field(
        selector: int | None,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.INT, FieldKind.OPTIONAL_INT],
        default: int | None = None,
    ) -> FieldSpec: ...
    @overload
    def model_field(
        selector: WplacePixelCoords,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.COORDS],
        default: str | None = None,
    ) -> FieldSpec: ...
    @overload
    def model_field(
        selector: tuple[int, int, int, int] | None,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.AREA],
    ) -> FieldSpec: ...
    @overload
    def model_field(
        selector: list[ColorName],
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.COLORS],
        choices: tuple[str, ...] = (),
    ) -> FieldSpec: ...
    @overload
    def model_field(
        selector: PurchaseConfig | None,
        *,
        group: FieldGroup,
        kind: Literal[FieldKind.PURCHASE],
    ) -> FieldSpec: ...


def model_field(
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
