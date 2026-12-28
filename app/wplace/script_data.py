import uuid

from pydantic import BaseModel, ConfigDict, Field

from app.schemas import WplacePixelCoords, to_camel_case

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
    map_state: ModuleReference


class ResolvedJs(_ScriptModel):
    modules: ScriptModules
    patch_version: str


class ScriptData(_ScriptModel):
    """Target pixel and submission data for one paint batch."""

    channel_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:8])
    paint_args: list[PaintArg]
    location: WplacePixelCoords
    modules: ScriptModules
    patch_version: str
