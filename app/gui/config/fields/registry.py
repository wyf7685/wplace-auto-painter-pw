from app.config import GlobalConfig
from app.i18n import TranslatableEnum
from app.schemas import UserConfig
from app.schemas.fields import FieldKind, FieldPath, RawValue

from .model import model_field
from .proxy import model_proxy
from .spec import FieldSpec


class FieldGroup(TranslatableEnum, tr_prefix="config.group"):
    """Rendered configuration group; registry sequence drives form layout."""

    NETWORK = "network"
    APPLICATION = "application"
    NOTIFICATIONS = "notifications"
    ACCOUNT = "account"
    TEMPLATE = "template"
    PAINTING = "painting"
    PURCHASE = "purchase"


_CONFIG = model_proxy(GlobalConfig)
_USER = model_proxy(UserConfig)
GLOBAL_FIELD_GROUPS: dict[FieldGroup, tuple[FieldSpec, ...]] = {
    FieldGroup.NETWORK: (
        model_field(_CONFIG.browser),
        model_field(_CONFIG.proxy),
    ),
    FieldGroup.APPLICATION: (
        model_field(_CONFIG.log_level),
        model_field(_CONFIG.language),
        model_field(_CONFIG.theme),
    ),
    FieldGroup.NOTIFICATIONS: (
        model_field(_CONFIG.check_update),
        model_field(_CONFIG.disable_notifications),
    ),
}

USER_FIELD_GROUPS: dict[FieldGroup, tuple[FieldSpec, ...]] = {
    FieldGroup.ACCOUNT: (
        model_field(_USER.identifier),
        model_field(_USER.credentials.token),
        model_field(_USER.credentials.cf_clearance),
    ),
    FieldGroup.TEMPLATE: (
        FieldSpec(
            path=("_template_source",),
            scope="user",
            kind=FieldKind.SOURCE,
            nullable=True,
            persisted=False,
            _default="",
        ),
        model_field(_USER.template.alias),
        model_field(_USER.template.coords),
        model_field(_USER.selected_area),
    ),
    FieldGroup.PAINTING: (
        model_field(_USER.preferred_colors),
        model_field(_USER.paint_input_mode),
        model_field(_USER.min_paint_charges),
        model_field(_USER.max_paint_charges),
    ),
    FieldGroup.PURCHASE: (model_field(_USER.auto_purchase),),
}

GLOBAL_FIELD_BY_PATH = {spec.path: spec for specs in GLOBAL_FIELD_GROUPS.values() for spec in specs}
USER_FIELD_BY_PATH = {spec.path: spec for specs in USER_FIELD_GROUPS.values() for spec in specs}
# The importer owns the persisted identifier; only the image picker is editable.
USER_FIELD_BY_PATH[("template", "file_id")] = model_field(_USER.template.file_id)


def default_globals() -> dict[FieldPath, RawValue]:
    """Return an isolated mapping of global field paths to raw defaults."""
    return {path: spec.default for path, spec in GLOBAL_FIELD_BY_PATH.items()}


def default_user_fields(identifier: str = "user-1") -> dict[FieldPath, RawValue]:
    """Return isolated raw defaults for a user, optionally setting its identifier."""
    fields = {path: spec.default for path, spec in USER_FIELD_BY_PATH.items()}
    fields[("identifier",)] = identifier
    return fields
