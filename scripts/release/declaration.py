import tomllib

from packaging.version import Version
from pydantic import Field, model_validator

from app.const import PROJECT_ROOT
from app.update.model import ReleaseCompatibility
from app.version import UPDATER_PROTOCOL

BASELINE = Version("0.2.0")


class UpdateDeclaration(ReleaseCompatibility):
    required_updater_protocol: int = Field(strict=True, ge=1, le=UPDATER_PROTOCOL)

    @model_validator(mode="after")
    def validate_protocol(self) -> UpdateDeclaration:
        minimum = Version(self.min_upgrade_version)
        if self.version.startswith("0.3.") and self.required_updater_protocol != 1:
            raise ValueError("Releases in the 0.3.x migration window must require updater protocol 1")
        after_window = Version(self.version) >= Version("0.4.0")
        if self.required_updater_protocol == 1 and (minimum > BASELINE or after_window):
            raise ValueError("Updater protocol 1 cannot enforce upgrade compatibility")
        if after_window and minimum < Version("0.3.0"):
            raise ValueError("Releases from 0.4.0 must require at least 0.3.0")
        return self


def parse_declaration(source: str, *, current: bool = False) -> UpdateDeclaration | None:
    project = tomllib.loads(source)
    tool = project.get("tool", {})
    if not isinstance(tool, dict):
        raise TypeError("Expected a [tool] table")
    wplace = tool.get("wplace", {})
    if not isinstance(wplace, dict):
        raise TypeError("Expected a [tool.wplace] table")
    update = wplace.get("update")
    if update is None:
        return None
    metadata = project.get("project", {})
    if not isinstance(metadata, dict):
        raise TypeError("Expected a [project] table")
    if not isinstance(update, dict):
        raise TypeError("Expected a [tool.wplace.update] table")
    # Historical tags may contain fields that are no longer part of the current contract.
    if current:
        unknown = update.keys() - {"min_upgrade_version", "required_updater_protocol"}
        if unknown:
            raise ValueError(f"Unknown [tool.wplace.update] fields: {', '.join(sorted(unknown))}")
    declaration = UpdateDeclaration.model_validate(
        {
            "version": metadata.get("version"),
            "min_upgrade_version": update.get("min_upgrade_version"),
            "required_updater_protocol": update.get("required_updater_protocol"),
        }
    )
    if not current:
        return declaration
    if declaration.min_upgrade_version == declaration.version:
        raise ValueError("min_upgrade_version must be lower than the project version")
    if declaration.version.startswith("0.3.") and declaration.min_upgrade_version != str(BASELINE):
        raise ValueError(f"Releases in the 0.3.x migration window must set min_upgrade_version to {BASELINE}")
    return declaration


def read_declaration() -> UpdateDeclaration:
    declaration = parse_declaration(PROJECT_ROOT.joinpath("pyproject.toml").read_text("utf-8"), current=True)
    if declaration is None:
        raise ValueError("Missing [tool.wplace.update] declaration")
    return declaration


def read_project_version() -> str:
    return read_declaration().version


def read_required_updater_protocol() -> int:
    return read_declaration().required_updater_protocol
