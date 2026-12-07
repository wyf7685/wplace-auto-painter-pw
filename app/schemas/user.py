lazy from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
lazy from bot7685_ext.wplace.consts import COLORS_ID, ColorName
lazy from playwright._impl._api_structures import SetCookieParam

lazy from .template import TemplateConfig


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


class WplaceCredentials(BaseModel):
    token: SecretStr = Field(description="WPlace cookie 'j' value")
    cf_clearance: SecretStr | None = Field(
        default=None, description="WPlace cookie 'cf_clearance' value, could be null if not needed"
    )

    @field_validator("token")
    @classmethod
    def validate_token(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("token cannot be empty")
        return value

    def to_pw_cookies(self) -> list[SetCookieParam]:
        cookies: list[SetCookieParam] = [_construct_pw_cookie("j", self.token.get_secret_value())]
        if self.cf_clearance:
            cookies.append(_construct_pw_cookie("cf_clearance", self.cf_clearance.get_secret_value()))
        return cookies


class PurchaseMaxChargeConfig(BaseModel):
    type: Literal["max_charges"]
    target_max: int | None = Field(default=None, ge=0)
    retain_droplets: int = Field(default=0, ge=0)


class PurchaseChargeConfig(BaseModel):
    type: Literal["charges"]
    retain_droplets: int = Field(default=0, ge=0)


class UserConfig(BaseModel):
    identifier: str = Field(description="User identifier, for logging purposes")
    credentials: WplaceCredentials = Field(description="Wplace authentication credentials")
    template: TemplateConfig = Field(description="Template configuration")
    preferred_colors: list[ColorName] = Field(
        default_factory=list,
        description="List of preferred color names to use when painting, in order of preference",
    )
    selected_area: tuple[int, int, int, int] | None = Field(
        default=None,
        description="Optional selected area on the template image as (x, y, w, h)",
    )
    auto_purchase: PurchaseMaxChargeConfig | PurchaseChargeConfig | None = Field(
        default=None,
        discriminator="type",
        description="Optional automatic charge purchasing configuration",
    )
    paint_input_mode: Literal["click", "space_drag", "space_drag_retrace"] = Field(
        default="click",
        description="Browser input method used to queue pixels before submission",
    )
    min_paint_charges: int = Field(
        default=30,
        description="Minimum number of charges required to start painting",
    )
    max_paint_charges: int | None = Field(
        default=None,
        description="Maximum number of charges to use for single paint loop, null means no limit",
    )

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        identifier = value.strip()
        if not identifier:
            raise ValueError("identifier cannot be empty")
        return identifier

    @field_validator("selected_area")
    @classmethod
    def validate_selected_area(cls, value: tuple[int, int, int, int] | None) -> tuple[int, int, int, int] | None:
        if value is None:
            return value
        x, y, w, h = value
        if x < 0 or y < 0:
            raise ValueError("selected_area x/y must be >= 0")
        if w <= 0 or h <= 0:
            raise ValueError("selected_area width/height must be > 0")
        return value

    @model_validator(mode="after")
    def validate_charges(self) -> UserConfig:
        if self.min_paint_charges <= 0:
            raise ValueError("min_paint_charges must be > 0")
        if self.max_paint_charges is not None:
            if self.max_paint_charges <= 0:
                raise ValueError("max_paint_charges must be > 0")
            if self.max_paint_charges < self.min_paint_charges:
                raise ValueError("max_paint_charges must be >= min_paint_charges")
        return self

    def preferred_colors_rank(self) -> list[int]:
        ranks = [len(COLORS_ID)] * (len(COLORS_ID) + 1)
        for r, name in enumerate[ColorName](self.preferred_colors):
            ranks[COLORS_ID[name]] = r
        return ranks
