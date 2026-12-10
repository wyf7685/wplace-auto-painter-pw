from app.config import Config
from app.schemas import UserConfig
from app.schemas.fields import FieldGroup, FieldKind, FieldPath, RawValue

from .model import model_field
from .proxy import model_proxy
from .spec import FieldSpec

_CONFIG = model_proxy(Config)
_USER = model_proxy(UserConfig)
GLOBAL_FIELDS: tuple[FieldSpec, ...] = (
    model_field(_CONFIG.browser, group=FieldGroup.NETWORK),
    model_field(_CONFIG.proxy, group=FieldGroup.NETWORK),
    model_field(_CONFIG.log_level, group=FieldGroup.APPLICATION),
    model_field(_CONFIG.language, group=FieldGroup.APPLICATION),
    model_field(_CONFIG.check_update, group=FieldGroup.NOTIFICATIONS),
    model_field(_CONFIG.disable_notifications, group=FieldGroup.NOTIFICATIONS),
)

USER_FIELDS: tuple[FieldSpec, ...] = (
    model_field(_USER.identifier, group=FieldGroup.ACCOUNT),
    model_field(_USER.credentials.token, group=FieldGroup.ACCOUNT),
    model_field(_USER.credentials.cf_clearance, group=FieldGroup.ACCOUNT),
    model_field(_USER.template.file_id, group=FieldGroup.TEMPLATE),
    model_field(_USER.template.coords, group=FieldGroup.TEMPLATE),
    FieldSpec(
        path=("_template_source",),
        scope="user",
        group=FieldGroup.TEMPLATE,
        kind=FieldKind.SOURCE,
        nullable=True,
        persisted=False,
        _default="",
    ),
    model_field(_USER.selected_area, group=FieldGroup.TEMPLATE),
    model_field(_USER.preferred_colors, group=FieldGroup.PAINTING),
    model_field(_USER.paint_input_mode, group=FieldGroup.PAINTING),
    model_field(_USER.min_paint_charges, group=FieldGroup.PAINTING),
    model_field(_USER.max_paint_charges, group=FieldGroup.PAINTING),
    model_field(_USER.auto_purchase, group=FieldGroup.PURCHASE),
)

GLOBAL_FIELD_BY_PATH = {spec.path: spec for spec in GLOBAL_FIELDS}
USER_FIELD_BY_PATH = {spec.path: spec for spec in USER_FIELDS}
FIELD_BY_PATH = GLOBAL_FIELD_BY_PATH | USER_FIELD_BY_PATH


def default_globals() -> dict[FieldPath, RawValue]:
    """Return an isolated mapping of global field paths to raw defaults."""
    return {spec.path: spec.default for spec in GLOBAL_FIELDS}


def default_user_fields(identifier: str = "user-1") -> dict[FieldPath, RawValue]:
    """Return isolated raw defaults for a user, optionally setting its identifier."""
    fields = {spec.path: spec.default for spec in USER_FIELDS}
    fields[("identifier",)] = identifier
    return fields
