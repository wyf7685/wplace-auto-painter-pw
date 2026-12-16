lazy import base64
lazy import uuid

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.wplace import to_camel_case

type Coordinate = tuple[int, int]
type PaintArg = tuple[Coordinate, Coordinate, int]


class _ScriptModel(BaseModel):
    model_config = ConfigDict(frozen=True, alias_generator=to_camel_case, validate_by_name=True)


class ModuleReference(_ScriptModel):
    export_name: str
    module_path: str


class ScriptModules(_ScriptModel):
    painter: ModuleReference
    worker: ModuleReference
    season: ModuleReference


class ResolvedJs(_ScriptModel):
    modules: ScriptModules
    patch_version: str


class ScriptLocation(_ScriptModel):
    lat: float
    lng: float
    zoom: int


class ScriptData(_ScriptModel):
    """Wire format shared with scripts/paint_btn.ts."""

    channel_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:8])
    paint_args: list[PaintArg]
    location: ScriptLocation
    modules: ScriptModules
    patch_version: str

    def encode(self) -> str:
        # atob returns a binary string, so JSON must be ASCII before encoding.
        payload = self.model_dump_json(by_alias=True, ensure_ascii=True)
        return base64.b64encode(payload.encode("ascii")).decode("ascii")
