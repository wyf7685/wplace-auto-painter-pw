from bot7685_ext.wplace.consts import ALL_COLORS

from app.config import Config
from app.schemas import UserConfig
lazy from app.schemas import TemplateConfig, WplaceCredentials

from .model import model_field
from .proxy import model_proxy
from .spec import FieldSpec
from .types import FieldGroup, FieldKind, FieldPath, RawValue

_CONFIG = model_proxy(Config)
_USER = model_proxy(UserConfig)
GLOBAL_FIELDS: tuple[FieldSpec, ...] = (
    model_field(
        _CONFIG.browser,
        group=FieldGroup.NETWORK,
        kind=FieldKind.ENUM,
    ),
    model_field(
        _CONFIG.proxy,
        group=FieldGroup.NETWORK,
        kind=FieldKind.TEXT,
    ),
    model_field(
        _CONFIG.log_level,
        group=FieldGroup.APPLICATION,
        kind=FieldKind.ENUM,
    ),
    model_field(
        _CONFIG.language,
        group=FieldGroup.APPLICATION,
        kind=FieldKind.ENUM,
    ),
    model_field(
        _CONFIG.check_update,
        group=FieldGroup.NOTIFICATIONS,
        kind=FieldKind.BOOL,
    ),
    model_field(
        _CONFIG.disable_notifications,
        group=FieldGroup.NOTIFICATIONS,
        kind=FieldKind.BOOL,
    ),
)

USER_FIELDS: tuple[FieldSpec, ...] = (
    model_field(
        _USER.identifier,
        group=FieldGroup.ACCOUNT,
        kind=FieldKind.TEXT,
        default="user-1",
    ),
    model_field(
        _USER.credentials.token,
        group=FieldGroup.ACCOUNT,
        kind=FieldKind.MULTILINE,
        default="",
    ),
    model_field(
        _USER.credentials.cf_clearance,
        group=FieldGroup.ACCOUNT,
        kind=FieldKind.MULTILINE,
    ),
    model_field(
        _USER.template.file_id,
        group=FieldGroup.TEMPLATE,
        kind=FieldKind.TEXT,
        default="",
    ),
    model_field(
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
    model_field(
        _USER.selected_area,
        group=FieldGroup.TEMPLATE,
        kind=FieldKind.AREA,
    ),
    model_field(
        _USER.preferred_colors,
        group=FieldGroup.PAINTING,
        kind=FieldKind.COLORS,
        choices=tuple(str(color) for color in ALL_COLORS),
    ),
    model_field(
        _USER.paint_input_mode,
        group=FieldGroup.PAINTING,
        kind=FieldKind.ENUM,
    ),
    model_field(
        _USER.min_paint_charges,
        group=FieldGroup.PAINTING,
        kind=FieldKind.INT,
    ),
    model_field(
        _USER.max_paint_charges,
        group=FieldGroup.PAINTING,
        kind=FieldKind.OPTIONAL_INT,
    ),
    model_field(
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
