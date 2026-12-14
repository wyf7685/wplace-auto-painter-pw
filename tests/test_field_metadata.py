import json
from typing import Literal, get_args, get_origin

import pytest
from bot7685_ext.wplace.consts import ALL_COLORS, ColorName
from pydantic import BaseModel, SecretStr

from app.config import GlobalConfig
from app.const import assets
from app.gui.config.persistence import (
    GLOBAL_FIELD_BY_PATH,
    GLOBAL_FIELD_GROUPS,
    USER_FIELD_BY_PATH,
    USER_FIELD_GROUPS,
    ConfigEditSession,
    FieldGroup,
    FieldKind,
    FieldPath,
    FieldSpec,
    RawValue,
)
from app.schemas import PurchaseConfig, TemplateConfig, UserConfig, WplaceCredentials, WplacePixelCoords


@pytest.mark.parametrize(
    ("kind", "nullable", "raw"),
    [
        (FieldKind.TEXT, True, None),
        (FieldKind.MULTILINE, True, None),
        (FieldKind.SOURCE, True, None),
        (FieldKind.TEXT, False, None),
        (FieldKind.MULTILINE, True, {}),
        (FieldKind.SOURCE, False, 0),
    ],
)
def test_text_codecs_only_accept_none_for_nullable_fields(kind: FieldKind, nullable: bool, raw: RawValue) -> None:
    spec = FieldSpec(path=("proxy",), kind=kind, scope="global", nullable=nullable)
    if raw is None and nullable:
        assert spec.to_config(raw) is None
    else:
        with pytest.raises(TypeError, match="Expected text"):
            spec.to_config(raw)


def _resolve_annotation(root: type[BaseModel], path: FieldPath) -> object:
    cur: type[BaseModel] = root
    for part in path[:-1]:
        ann = cur.model_fields[part].annotation
        assert isinstance(ann, type)
        assert issubclass(ann, BaseModel)
        cur = ann
    return cur.model_fields[path[-1]].annotation


@pytest.mark.parametrize(
    "spec",
    [s for s in (*GLOBAL_FIELD_BY_PATH.values(), *USER_FIELD_BY_PATH.values()) if s.persisted],
    ids=lambda s: f"{s.scope}.{'.'.join(s.path)}",
)
def test_registered_editor_kind_matches_model_annotation(spec: FieldSpec) -> None:
    root = GlobalConfig if spec.scope == "global" else UserConfig
    ann = _resolve_annotation(root, spec.path)
    match spec.kind:
        case FieldKind.TEXT | FieldKind.MULTILINE:
            ok = ann in (str, str | None, SecretStr, SecretStr | None)
        case FieldKind.ENUM:
            ok = get_origin(ann) is Literal and get_args(ann) == spec.choices
        case FieldKind.BOOL:
            ok = ann is bool
        case FieldKind.INT:
            ok = ann is int
        case FieldKind.OPTIONAL_INT:
            ok = ann == int | None
        case FieldKind.COORDS:
            ok = ann is WplacePixelCoords
        case FieldKind.AREA:
            ok = ann in (tuple[int, int, int, int], tuple[int, int, int, int] | None)
        case FieldKind.COLORS:
            ok = ann == list[ColorName]
        case FieldKind.PURCHASE:
            ok = ann in (PurchaseConfig, PurchaseConfig | None)
        case _:
            ok = False
    assert ok, f"{spec.scope}.{'.'.join(spec.path)}: {spec.kind} incompatible with {ann}"


def test_registry_covers_all_editable_model_fields() -> None:
    expected_globals = {(name,) for name in GlobalConfig.model_fields}
    expected_users: set[tuple[str, ...]] = {
        (name,) for name in UserConfig.model_fields if name not in {"credentials", "template"}
    }
    expected_users.update(("credentials", name) for name in WplaceCredentials.model_fields)
    expected_users.update(("template", name) for name in TemplateConfig.model_fields)
    assert {s.path for s in GLOBAL_FIELD_BY_PATH.values() if s.persisted} == expected_globals
    assert {s.path for s in USER_FIELD_BY_PATH.values() if s.persisted} == expected_users


def test_registry_has_unique_paths_and_only_the_template_source_is_transient() -> None:
    all_specs = [s for groups in (GLOBAL_FIELD_GROUPS, USER_FIELD_GROUPS) for specs in groups.values() for s in specs]
    assert len({s.path for s in all_specs}) == len(all_specs)
    assert all(s.persisted for s in GLOBAL_FIELD_BY_PATH.values())
    assert {s.path for s in USER_FIELD_BY_PATH.values() if not s.persisted} == {("_template_source",)}


def test_registry_choices_and_isolated_color_defaults() -> None:
    for spec in (*GLOBAL_FIELD_BY_PATH.values(), *USER_FIELD_BY_PATH.values()):
        assert len(spec.choices) == len(spec.choice_labels)
        if spec.kind is FieldKind.ENUM:
            with pytest.raises(ValueError, match="Unknown option"):
                spec.to_config(spec.choice_labels[0])
    session = ConfigEditSession()
    colors = session.add_user().fields[("preferred_colors",)]
    assert isinstance(colors, list)
    colors.append(next(iter(ALL_COLORS)))
    assert session.add_user().fields[("preferred_colors",)] == []


def test_registry_translation_keys_and_groups_align_across_locales() -> None:
    assert set(GLOBAL_FIELD_GROUPS) | set(USER_FIELD_GROUPS) == set(FieldGroup)
    assert not (set(GLOBAL_FIELD_GROUPS) & set(USER_FIELD_GROUPS))
    editable = [
        spec for groups in (GLOBAL_FIELD_GROUPS, USER_FIELD_GROUPS) for specs in groups.values() for spec in specs
    ]
    for spec in editable:
        prefix = "config.fields." + ("users." if spec.scope == "user" else "") + ".".join(spec.path)
        assert spec.label_key == f"{prefix}.label"
        assert spec.help_key == f"{prefix}.help"
        assert spec.placeholder_key == f"{prefix}.placeholder"

    purchase = USER_FIELD_BY_PATH[("auto_purchase",)]
    for locale in ("zh_CN", "en_US"):
        table = json.loads((assets.locales / f"{locale}.json").read_text(encoding="utf-8"))
        for group in FieldGroup:
            assert f"config.group.{group}" in table
        for spec in editable:
            assert spec.label_key in table
            for choice_key in spec.choice_labels:
                assert choice_key in table
        for child in ("target_max", "retain_droplets"):
            assert purchase.text_key("label", child) in table
