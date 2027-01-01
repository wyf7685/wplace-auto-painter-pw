from pathlib import Path, PureWindowsPath
from typing import Annotated

from pydantic import BaseModel, Field, field_validator, model_validator
lazy from bot7685_ext.wplace import template_dimensions

lazy from app import const

from .coords import WplacePixelCoords
from .fields import FieldKind, FieldMetadata
lazy from .errors import ValidationErrorCode


def validate_area_box(area: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x, y, w, h = area
    if x < 0 or y < 0:
        raise ValidationErrorCode.SELECTED_AREA_ORIGIN.error()
    if w <= 0 or h <= 0:
        raise ValidationErrorCode.SELECTED_AREA_SIZE.error()
    return area


class TemplateConfig(BaseModel):
    file_id: Annotated[str, FieldMetadata(draft_default="")] = Field(
        description="Stored template image identifier, managed by the importer"
    )
    alias: str | None = Field(default=None, description="Optional display name, independent of the stored image")
    coords: Annotated[
        WplacePixelCoords,
        FieldMetadata(FieldKind.COORDS, draft_default="(Tl X: 0, Tl Y: 0, Px X: 0, Px Y: 0)"),
    ] = Field(description="Top-left pixel coordinates of the template on the canvas")

    @field_validator("file_id")
    @classmethod
    def validate_file_id(cls, value: str) -> str:
        file_id = value.strip()
        if not file_id:
            raise ValidationErrorCode.TEMPLATE_FILE_ID_EMPTY.error()
        if (
            file_id in {".", ".."}
            or "/" in file_id
            or "\\" in file_id
            or ":" in file_id
            or "\0" in file_id
            or Path(file_id).name != file_id
            or PureWindowsPath(file_id).name != file_id
        ):
            raise ValidationErrorCode.TEMPLATE_FILE_ID_INVALID.error()
        return file_id

    @field_validator("coords")
    @classmethod
    def validate_coords(cls, value: WplacePixelCoords) -> WplacePixelCoords:
        return value.validate_bounds()

    @staticmethod
    def path_for_id(file_id: str) -> Path:
        """Locate a validated template ID even when the rest of a draft is incomplete."""
        return const.TEMPLATES_DIR / f"{file_id}.png"

    @property
    def file(self) -> Path:
        return self.path_for_id(self.file_id)

    def read_bytes(self) -> bytes:
        return self.file.read_bytes()

    @property
    def crop_area(self) -> tuple[int, int, int, int] | None:
        return None

    def get_coords(self) -> tuple[WplacePixelCoords, WplacePixelCoords]:
        w, h = template_dimensions(self.read_bytes())
        return self.coords, self.coords.offset(w - 1, h - 1)

    def crop(self, selected: tuple[int, int, int, int]) -> CroppedTemplateConfig:
        return CroppedTemplateConfig(
            file_id=self.file_id,
            alias=self.alias,
            coords=self.coords,
            selected=selected,
        )


class CroppedTemplateConfig(TemplateConfig):
    selected: tuple[int, int, int, int]

    @field_validator("selected")
    @classmethod
    def validate_selected(cls, value: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        return validate_area_box(value)

    @model_validator(mode="after")
    def clip_selected(self) -> CroppedTemplateConfig:
        width, height = template_dimensions(self.read_bytes())
        x, y, w, h = self.selected
        if x >= width or y >= height:
            raise ValueError(f"Selected area {self.selected} does not overlap template dimensions {width}x{height}.")
        self.selected = x, y, min(w, width - x), min(h, height - y)
        return self

    @property
    def crop_area(self) -> tuple[int, int, int, int]:
        return self.selected

    def get_coords(self) -> tuple[WplacePixelCoords, WplacePixelCoords]:
        x, y, w, h = self.selected
        st = self.coords.offset(x, y)
        ed = st.offset(w - 1, h - 1)
        return st, ed

    def crop(self, selected: tuple[int, int, int, int]) -> CroppedTemplateConfig:
        x0, y0, _, _ = self.selected
        x1, y1, w, h = selected
        return super().crop((x0 + x1, y0 + y1, w, h))
