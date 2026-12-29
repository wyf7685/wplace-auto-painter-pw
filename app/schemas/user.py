from typing import Annotated, Literal

from bot7685_ext.wplace.consts import ALL_COLORS, COLORS_ID, ColorName
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FieldSerializationInfo,
    SecretStr,
    ValidationInfo,
    field_serializer,
    field_validator,
)
lazy from playwright._impl._api_structures import SetCookieParam

from app.i18n import TranslatableEnum

from .fields import FieldKind, FieldMetadata
from .template import TemplateConfig, validate_area_box
lazy from .errors import ValidationErrorCode


def _construct_pw_cookie(name: str, value: str) -> SetCookieParam:
    return {
        "name": name,
        "value": value,
        "domain": ".wplace.live",
        "path": "/",
        "httpOnly": False,
        "secure": True,
        "sameSite": "Lax",
    }


CREDENTIALS_STORAGE_CONTEXT = sentinel("credentials_storage_context")


class WplaceCredentials(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    token: Annotated[SecretStr, FieldMetadata(FieldKind.MULTILINE, draft_default="")] = Field(
        description="WPlace cookie 'j' value"
    )
    cf_clearance: Annotated[SecretStr | None, FieldKind.MULTILINE] = Field(
        default=None, description="WPlace cookie 'cf_clearance' value, could be null if not needed"
    )

    @field_validator("token")
    @classmethod
    def validate_token(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValidationErrorCode.TOKEN_EMPTY.error()
        return value

    @field_serializer("token", "cf_clearance")
    def dump_credentials(self, value: SecretStr | None, info: FieldSerializationInfo) -> str | None:
        if value is None:
            return None
        if info.context is CREDENTIALS_STORAGE_CONTEXT:
            return value.get_secret_value()
        return str(value)

    def to_pw_cookies(self, *, include_clearance: bool = True) -> list[SetCookieParam]:
        cookies: list[SetCookieParam] = [_construct_pw_cookie("j", self.token.get_secret_value())]
        if include_clearance and self.cf_clearance:
            cookies.append(_construct_pw_cookie("cf_clearance", self.cf_clearance.get_secret_value()))
        return cookies


class PurchaseMaxChargeConfig(BaseModel):
    type: Literal["max_charges"]
    target_max: int | None = Field(default=None, ge=0)
    retain_droplets: int = Field(default=0, ge=0)


class PurchaseChargeConfig(BaseModel):
    type: Literal["charges"]
    retain_droplets: int = Field(default=0, ge=0)


type PurchaseConfig = PurchaseMaxChargeConfig | PurchaseChargeConfig


class PaintInputMode(TranslatableEnum, tr_prefix="config.choice.paint_input_mode"):
    CLICK = "click"
    SPACE_DRAG = "space_drag"
    SPACE_DRAG_RETRACE = "space_drag_retrace"


class UserConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    identifier: Annotated[str, FieldMetadata(draft_default="user-1")] = Field(
        description="User identifier, for logging purposes"
    )
    credentials: WplaceCredentials = Field(description="Wplace authentication credentials")
    template: TemplateConfig = Field(description="Template configuration")
    preferred_colors: Annotated[list[ColorName], FieldMetadata(FieldKind.COLORS, choices=tuple(ALL_COLORS))] = Field(
        default_factory=list,
        description="List of preferred color names to use when painting, in order of preference",
    )
    selected_area: Annotated[tuple[int, int, int, int] | None, FieldKind.AREA] = Field(
        default=None,
        description="Optional selected area on the template image as (x, y, w, h)",
    )
    auto_purchase: Annotated[PurchaseConfig | None, FieldKind.PURCHASE] = Field(
        default=None,
        discriminator="type",
        description="Optional automatic charge purchasing configuration",
    )
    paint_input_mode: PaintInputMode = Field(
        default=PaintInputMode.CLICK,
        description="Browser input method used to queue pixels before submission",
    )
    min_paint_charges: int = Field(
        default=30,
        gt=0,
        description="Minimum number of charges required to start painting",
    )
    max_paint_charges: int | None = Field(
        default=None,
        gt=0,
        description="Maximum number of charges to use for single paint loop, null means no limit",
    )

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        identifier = value.strip()
        if not identifier:
            raise ValidationErrorCode.IDENTIFIER_EMPTY.error()
        return identifier

    @field_validator("selected_area")
    @classmethod
    def validate_selected_area(cls, value: tuple[int, int, int, int] | None) -> tuple[int, int, int, int] | None:
        return None if value is None else validate_area_box(value)

    @field_validator("max_paint_charges")
    @classmethod
    def validate_max_charges(cls, value: int | None, info: ValidationInfo) -> int | None:
        minimum = info.data.get("min_paint_charges")
        if value is not None and minimum is not None and value < minimum:
            raise ValidationErrorCode.MAX_CHARGES_TOO_LOW.error()
        return value

    def preferred_colors_rank(self) -> list[int]:
        ranks = [len(COLORS_ID)] * (len(COLORS_ID) + 1)
        for r, name in enumerate[ColorName](self.preferred_colors):
            ranks[COLORS_ID[name]] = r
        return ranks
