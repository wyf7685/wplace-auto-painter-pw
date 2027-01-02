from pydantic import BaseModel, ConfigDict

from app.schemas import WplacePixelCoords, to_camel_case

type Coordinate = tuple[int, int]
type PaintArg = tuple[Coordinate, Coordinate, int]


class _ScriptModel(BaseModel):
    model_config = ConfigDict(frozen=True, alias_generator=to_camel_case, validate_by_name=True)


class SiteResponse(_ScriptModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    status: int
    body: str
    cf_mitigated: str | None


class ModuleReference(_ScriptModel):
    export_name: str
    module_path: str


class SubmitModules(_ScriptModel):
    painter: ModuleReference
    worker: ModuleReference
    season: ModuleReference


class ScriptModules(_ScriptModel):
    submit: SubmitModules
    map_state: ModuleReference


class ResolvedJs(_ScriptModel):
    modules: ScriptModules
    patch_version: str
    build_version: str | None = None


class PaintBatch(_ScriptModel):
    location: WplacePixelCoords
    paint_args: list[PaintArg]
