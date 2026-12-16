from annotationlib import Format
from dataclasses import replace
from types import NoneType
from typing import Literal, LiteralString, TypeAliasType, cast, get_args, get_origin

lazy from pydantic import BaseModel, Discriminator
lazy from pydantic.fields import FieldInfo

from app.config import GlobalConfig
from app.schemas import UserConfig
from app.schemas.fields import DRAFT_DEFAULT_UNSET, FieldKind, FieldMetadata, RawValue

from .codecs import TEXT_KINDS, draft_value
from .proxy import ModelField, retrieve_field
from .spec import FieldSpec

type _LiteralStringSeq = tuple[LiteralString, ...]


def _field_is_nullable(info: FieldInfo) -> bool:
    return NoneType in get_args(info.annotation)


def _discriminator_choices(info: FieldInfo) -> _LiteralStringSeq:
    match info.discriminator:
        case str(discriminator) | Discriminator(discriminator=str(discriminator)):
            pass
        case _:
            raise ValueError("Unsupported discriminator type")

    pending: list[object] = [info.annotation]
    values: list[LiteralString] = []
    while pending:
        annotation = pending.pop()
        if isinstance(annotation, TypeAliasType):
            pending.append(annotation.evaluate_value(Format.VALUE))
        elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
            field_annotation = annotation.model_fields[discriminator].annotation
            if get_origin(field_annotation) is not Literal:
                raise ValueError(
                    f"Expected discriminator field {discriminator!r} to be a Literal, got {field_annotation!r}"
                )
            literal_members = get_args(field_annotation)
            if not all(isinstance(choice, str) for choice in literal_members):
                raise ValueError(
                    f"Expected discriminator field {discriminator!r} to be a Literal of str, got {field_annotation!r}"
                )
            values.extend(cast("_LiteralStringSeq", literal_members))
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


def _infer_field_kind(reference: ModelField) -> FieldKind:
    annotation = reference.info.annotation
    if annotation is bool:
        return FieldKind.BOOL
    if annotation is int:
        return FieldKind.INT
    if annotation == int | None:
        return FieldKind.OPTIONAL_INT
    if annotation in (str, str | None):
        return FieldKind.TEXT
    if get_origin(annotation) is Literal and all(isinstance(choice, str) for choice in get_args(annotation)):
        return FieldKind.ENUM
    raise ValueError(
        f"Model field {'.'.join(reference.path)!r} cannot infer FieldKind from {annotation!r}; "
        "specify FieldKind or FieldMetadata.kind"
    )


def _field_metadata(reference: ModelField) -> FieldMetadata:
    """Return metadata with a concrete kind, preserving explicit editing options."""
    metadata: FieldMetadata | None = None
    for item in reference.info.metadata:
        if isinstance(item, (FieldKind, FieldMetadata)):
            if metadata is not None:
                raise ValueError(
                    f"Model field {'.'.join(reference.path)!r} has multiple FieldKind/FieldMetadata entries"
                )
            metadata = FieldMetadata(item) if isinstance(item, FieldKind) else item
    if metadata is None:
        return FieldMetadata(_infer_field_kind(reference))
    if metadata.kind is None:
        return replace(metadata, kind=_infer_field_kind(reference))
    return metadata


def model_field(selector: object) -> FieldSpec:
    """Compile shared model editing metadata into a GUI field specification."""
    reference = retrieve_field(selector)
    if reference.model is GlobalConfig:
        scope = "global"
    elif reference.model is UserConfig:
        scope = "user"
    else:
        raise ValueError("GlobalConfig fields must be selected from GlobalConfig or UserConfig")

    metadata = _field_metadata(reference)
    kind = cast("FieldKind", metadata.kind)
    choices: _LiteralStringSeq = metadata.choices
    choice_labels: _LiteralStringSeq = choices
    if kind in {FieldKind.ENUM, FieldKind.PURCHASE}:
        if kind == FieldKind.ENUM:
            choices = cast("_LiteralStringSeq", get_args(reference.info.annotation))
        else:
            choices = ("none", *_discriminator_choices(reference.info))
        choice_labels = tuple(f"config.choice.{reference.path[-1]}.{choice.lower()}" for choice in choices)
    default = metadata.draft_default
    if default is DRAFT_DEFAULT_UNSET:
        default = _model_draft_default(reference.info, kind)
    return FieldSpec(
        path=reference.path,
        scope=scope,
        kind=kind,
        choices=choices,
        choice_labels=choice_labels,
        nullable=_field_is_nullable(reference.info),
        required=reference.info.is_required(),
        trim=metadata.trim,
        _default=default,
    )
