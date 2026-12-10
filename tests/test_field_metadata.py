from typing import Annotated, Literal, TypeForm, get_args, get_origin

import pytest
from bot7685_ext.wplace.consts import ALL_COLORS, ColorName
from pydantic import BaseModel, Field, SecretStr, ValidationError, create_model
from pydantic.fields import FieldInfo

from app.config import Config
from app.gui.config.fields.model import model_field
from app.gui.config.fields.proxy import model_proxy, retrieve_field
from app.gui.config.fields.registry import (
    GLOBAL_FIELD_BY_PATH,
    GLOBAL_FIELD_GROUPS,
    USER_FIELD_BY_PATH,
    USER_FIELD_GROUPS,
)
from app.gui.config.fields.spec import FieldSpec
from app.schemas import PurchaseConfig, TemplateConfig, UserConfig, WplaceCredentials, WplacePixelCoords
from app.schemas.fields import DRAFT_DEFAULT_UNSET, FieldKind, FieldMetadata, RawValue


def _compile(monkeypatch: pytest.MonkeyPatch, model: type[BaseModel]) -> FieldSpec:
    monkeypatch.setitem(Config.model_fields, "proxy", model.model_fields["value"])
    return model_field(model_proxy(Config).proxy)


@pytest.mark.parametrize("explicit_none", [False, True])
def test_draft_default_distinguishes_omission_from_explicit_none(
    monkeypatch: pytest.MonkeyPatch, explicit_none: bool
) -> None:
    metadata = FieldMetadata(
        draft_default=None if explicit_none else DRAFT_DEFAULT_UNSET,
    )

    class Example(BaseModel):
        value: Annotated[str | None, metadata] = "model-default"

    spec = _compile(monkeypatch, Example)

    assert spec.default == (None if explicit_none else "model-default")
    assert Example().value == "model-default"
    assert spec.to_config("") is None
    assert spec.to_config(spec.default) == spec.default
    assert Example.model_validate({"value": spec.to_config(spec.default)}).value == spec.default


@pytest.mark.parametrize("kind", [FieldKind.TEXT, FieldKind.MULTILINE, FieldKind.SOURCE])
@pytest.mark.parametrize("nullable", [False, True])
@pytest.mark.parametrize("raw", [None, False, 0, [], {}])
def test_text_codecs_only_accept_none_for_nullable_fields(kind: FieldKind, nullable: bool, raw: RawValue) -> None:
    spec = FieldSpec(path=("proxy",), kind=kind, scope="global", nullable=nullable)

    if raw is None and nullable:
        assert spec.to_config(raw) is None
    else:
        with pytest.raises(TypeError, match="Expected text"):
            spec.to_config(raw)


@pytest.mark.parametrize(
    "entries",
    [
        pytest.param((FieldMetadata(FieldKind.TEXT), FieldMetadata(FieldKind.TEXT, trim=False)), id="full-full"),
        pytest.param((FieldKind.TEXT, FieldKind.TEXT), id="kind-kind"),
        pytest.param((FieldKind.TEXT, FieldKind.ENUM), id="different-kinds"),
        pytest.param((FieldKind.TEXT, FieldMetadata(FieldKind.TEXT)), id="kind-full"),
        pytest.param((FieldMetadata(FieldKind.TEXT), FieldKind.TEXT), id="full-kind"),
        pytest.param((FieldMetadata(), FieldMetadata(trim=False)), id="inferred-full-full"),
        pytest.param((FieldKind.TEXT, FieldMetadata()), id="kind-inferred-full"),
    ],
)
def test_duplicate_editing_metadata_is_rejected(
    monkeypatch: pytest.MonkeyPatch, entries: tuple[FieldKind | FieldMetadata, ...]
) -> None:
    class Example(BaseModel):
        value: Annotated[str, "application metadata", *entries] = ""

    with pytest.raises(ValueError, match=r"^Model field 'proxy' has multiple FieldKind/FieldMetadata entries$"):
        _compile(monkeypatch, Example)


@pytest.mark.parametrize("metadata", [None, FieldMetadata()])
@pytest.mark.parametrize(
    ("annotation", "default", "kind", "raw", "expected"),
    [
        pytest.param(bool, False, FieldKind.BOOL, True, True, id="bool"),
        pytest.param(int, 3, FieldKind.INT, "4", 4, id="int"),
        pytest.param(int | None, None, FieldKind.OPTIONAL_INT, "", None, id="optional-int"),
        pytest.param(None | int, 3, FieldKind.OPTIONAL_INT, "4", 4, id="reversed-optional-int"),
        pytest.param(str, "initial", FieldKind.TEXT, " edited ", "edited", id="str"),
        pytest.param(str | None, None, FieldKind.TEXT, "", None, id="optional-str"),
        pytest.param(Literal["first", "second"], "first", FieldKind.ENUM, "second", "second", id="literal"),
    ],
)
def test_basic_types_infer_editor_metadata(
    monkeypatch: pytest.MonkeyPatch,
    metadata: FieldMetadata | None,
    annotation: TypeForm,
    default: RawValue,
    kind: FieldKind,
    raw: RawValue,
    expected: RawValue,
) -> None:
    field = FieldInfo(default=default, metadata=metadata and [metadata])
    model = create_model("Example", value=(annotation, field))

    spec = _compile(monkeypatch, model)

    assert spec.kind is kind
    assert spec.to_config(raw) == expected
    assert model.model_validate({"value": spec.to_config(raw)}).model_dump() == {"value": expected}
    assert spec.to_config(spec.default) == default
    if kind is FieldKind.ENUM:
        assert spec.choices == ("first", "second")


@pytest.mark.parametrize("metadata", [None, FieldMetadata(draft_default="")])
@pytest.mark.parametrize(
    "annotation",
    [
        float,
        bool | None,
        Literal[1, 2],
        Literal["first", 2],
        list[str],
        str | int,
        SecretStr,
        tuple[int, int, int, int],
    ],
)
def test_unsupported_types_require_an_explicit_kind(
    monkeypatch: pytest.MonkeyPatch, metadata: FieldMetadata | None, annotation: TypeForm
) -> None:
    field = FieldInfo(metadata=metadata and [metadata])
    model = create_model("Example", value=(annotation, field))

    with pytest.raises(ValueError, match=r"^Model field 'proxy' cannot infer FieldKind from .*specify FieldKind"):
        _compile(monkeypatch, model)


@pytest.mark.parametrize("metadata", [FieldKind.MULTILINE, FieldMetadata(FieldKind.MULTILINE, trim=False)])
def test_explicit_kind_overrides_inference(
    monkeypatch: pytest.MonkeyPatch, metadata: FieldKind | FieldMetadata
) -> None:
    class Example(BaseModel):
        value: Annotated[str, metadata] = "initial"

    spec = _compile(monkeypatch, Example)

    assert spec.kind is FieldKind.MULTILINE
    expected = " first\nsecond " if isinstance(metadata, FieldMetadata) else "first\nsecond"
    assert spec.to_config(" first\nsecond ") == expected


@pytest.mark.parametrize("default", [None, "model-default"])
def test_kind_shorthand_uses_model_defaults_and_default_text_codec(
    monkeypatch: pytest.MonkeyPatch, default: str | None
) -> None:
    class Example(BaseModel):
        value: Annotated[str | None, FieldKind.TEXT] = default

    spec = _compile(monkeypatch, Example)

    assert spec.default == ("" if default is None else default)
    assert spec.to_config("  edited  ") == "edited"
    assert spec.to_config("") is None


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param(spec, id=".".join(spec.translation_path))
        for spec in (*GLOBAL_FIELD_BY_PATH.values(), *USER_FIELD_BY_PATH.values())
        if spec.persisted
    ],
)
def test_registered_editor_kind_matches_model_annotation(spec: FieldSpec) -> None:
    selector: object = model_proxy(Config) if spec.scope == "global" else model_proxy(UserConfig)
    for part in spec.path:
        selector = getattr(selector, part)
    annotation = retrieve_field(selector).info.annotation
    match spec.kind:
        case FieldKind.TEXT:
            compatible = annotation in (str, str | None)
        case FieldKind.MULTILINE:
            compatible = annotation in (SecretStr, SecretStr | None)
        case FieldKind.BOOL:
            compatible = annotation is bool
        case FieldKind.INT:
            compatible = annotation is int
        case FieldKind.OPTIONAL_INT:
            compatible = annotation == int | None
        case FieldKind.ENUM:
            compatible = get_origin(annotation) is Literal and all(
                isinstance(choice, str) for choice in get_args(annotation)
            )
        case FieldKind.COORDS:
            compatible = annotation is WplacePixelCoords
        case FieldKind.AREA:
            compatible = annotation in (tuple[int, int, int, int], tuple[int, int, int, int] | None)
        case FieldKind.COLORS:
            compatible = annotation == list[ColorName]
        case FieldKind.PURCHASE:
            compatible = annotation in (PurchaseConfig, PurchaseConfig | None)
        case _:
            compatible = False
    assert compatible, f"{'.'.join(spec.translation_path)}: {spec.kind} is incompatible with {annotation}"


def test_required_field_needs_a_creation_default(monkeypatch: pytest.MonkeyPatch) -> None:
    class Example(BaseModel):
        value: str

    with pytest.raises(ValueError, match="explicit draft default"):
        _compile(monkeypatch, Example)


def test_creation_default_does_not_make_model_field_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    class Example(BaseModel):
        value: Annotated[str, FieldMetadata(draft_default="")]

    spec = _compile(monkeypatch, Example)

    assert spec.required
    assert spec.default == ""
    with pytest.raises(ValidationError, match="Field required"):
        Example.model_validate({})


def test_unrelated_metadata_and_constraints_survive_compilation(monkeypatch: pytest.MonkeyPatch) -> None:
    class Example(BaseModel):
        value: Annotated[int, "application metadata"] = Field(default=3, gt=0)

    spec = _compile(monkeypatch, Example)

    assert spec.default == "3"
    assert spec.to_config("4") == 4
    assert Example.model_validate({"value": spec.to_config("4")}).value == 4
    with pytest.raises(ValidationError, match="greater than 0"):
        Example.model_validate({"value": 0})


def test_text_codec_uses_metadata_trimming_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    class Example(BaseModel):
        value: Annotated[str, FieldMetadata(trim=False)] = ""

    spec = _compile(monkeypatch, Example)

    assert spec.to_config(" cookie-value ") == " cookie-value "


def test_enum_codec_serializes_model_choices_not_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    class Example(BaseModel):
        value: Literal["first", "second"] = "first"

    spec = _compile(monkeypatch, Example)

    assert Example.model_validate({"value": spec.to_config("second")}).value == "second"
    with pytest.raises(ValueError, match="Unknown option"):
        spec.to_config(spec.choice_labels[1])


@pytest.mark.parametrize("metadata", [FieldKind.TEXT, FieldMetadata(FieldKind.TEXT), FieldMetadata()])
def test_metadata_does_not_change_persisted_values_or_json_schema(metadata: FieldKind | FieldMetadata) -> None:
    class Plain(BaseModel):
        value: str = Field(default="value", description="Field description")

    class AnnotatedModel(BaseModel):
        value: Annotated[str, metadata] = Field(default="value", description="Field description")

    plain_schema = Plain.model_json_schema()
    annotated_schema = AnnotatedModel.model_json_schema()
    annotated_schema["title"] = plain_schema["title"]

    assert annotated_schema == plain_schema
    assert AnnotatedModel().model_dump() == Plain().model_dump()

    data = {"value": " edited value "}
    assert AnnotatedModel.model_validate(data).model_dump() == Plain.model_validate(data).model_dump() == data


def test_registry_covers_all_editable_model_fields() -> None:
    expected_globals = {(name,) for name in Config.model_fields if name != "users"}
    expected_users: set[tuple[str, ...]] = {
        (name,) for name in UserConfig.model_fields if name not in {"credentials", "template"}
    }
    expected_users.update(("credentials", name) for name in WplaceCredentials.model_fields)
    expected_users.update(("template", name) for name in TemplateConfig.model_fields)

    assert {spec.path for spec in GLOBAL_FIELD_BY_PATH.values() if spec.persisted} == expected_globals
    assert {spec.path for spec in USER_FIELD_BY_PATH.values() if spec.persisted} == expected_users


def test_registry_has_unique_paths_and_only_the_template_source_is_transient() -> None:
    all_specs = [
        spec for groups in (GLOBAL_FIELD_GROUPS, USER_FIELD_GROUPS) for specs in groups.values() for spec in specs
    ]

    assert len({spec.path for spec in all_specs}) == len(all_specs)
    assert all(spec.persisted for spec in GLOBAL_FIELD_BY_PATH.values())
    assert {spec.path for spec in USER_FIELD_BY_PATH.values() if not spec.persisted} == {("_template_source",)}


def test_registry_choices_have_matching_labels_and_preserve_palette_order() -> None:
    for spec in (*GLOBAL_FIELD_BY_PATH.values(), *USER_FIELD_BY_PATH.values()):
        assert len(spec.choices) == len(spec.choice_labels)
    colors = next(spec for spec in USER_FIELD_BY_PATH.values() if spec.kind is FieldKind.COLORS)

    assert colors.choices == tuple(ALL_COLORS)
    assert colors.to_config([colors.choices[-1], colors.choices[0]]) == [colors.choices[-1], colors.choices[0]]


def test_new_user_color_defaults_are_isolated() -> None:
    from app.gui.config.session import ConfigEditSession

    session = ConfigEditSession()
    colors = session.users[0].fields[("preferred_colors",)]
    assert isinstance(colors, list)
    colors.append(next(iter(ALL_COLORS)))
    added = session.add_user()

    assert added.fields[("preferred_colors",)] == []
