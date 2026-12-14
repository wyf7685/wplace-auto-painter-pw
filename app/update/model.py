import re
from dataclasses import dataclass
lazy import platform
lazy import sys
lazy from pathlib import Path, PureWindowsPath
lazy from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
lazy from packaging.version import InvalidVersion, Version

lazy from app.const import APP_NAME

_WINDOWS_RESERVED_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$", re.IGNORECASE)


def is_safe_filename_segment(segment: str) -> bool:
    if (
        not segment
        or segment in {".", ".."}
        or segment.rstrip(" .") != segment
        or any(sep in segment for sep in ("/", "\\", ":", "\x00"))
        or _WINDOWS_RESERVED_RE.match(segment) is not None
        or Path(segment).name != segment
        or PureWindowsPath(segment).name != segment
    ):
        return False
    return not any(ord(ch) < 0x20 for ch in segment)


class UpdateError(Exception):
    """Base error raised by the application updater."""


class UpdateProtocolError(UpdateError):
    """The release requires a newer updater protocol."""


class UpdatePathError(UpdateError):
    """No supported upgrade path starts at the installed version."""


class MigrationPendingError(UpdateError):
    """The installed release must finish migrating user data before updating."""


class ReleaseAssetSpec(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    name: str = Field(min_length=1)
    size: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("name")
    @classmethod
    def validate_name(cls, name: str) -> str:
        if not is_safe_filename_segment(name):
            raise ValueError(f"Unsafe release asset name: {name!r}")
        return name


STABLE_VERSION = r"^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}$"


class ReleaseCompatibility(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    version: str = Field(pattern=STABLE_VERSION)
    min_upgrade_version: str = Field(pattern=STABLE_VERSION)

    @model_validator(mode="after")
    def validate_range(self) -> ReleaseCompatibility:
        if Version(self.min_upgrade_version) > Version(self.version):
            raise ValueError("Minimum upgrade version exceeds release version")
        return self

    def accepts(self, local: Version) -> bool:
        return Version(self.min_upgrade_version) <= local < Version(self.version)


class UpdateManifest(ReleaseCompatibility):
    schema_version: Literal[1]
    compatible_releases: list[ReleaseCompatibility]
    tag: str
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    updater_protocol: int = Field(ge=1)
    assets: dict[str, ReleaseAssetSpec]

    @model_validator(mode="after")
    def validate_version_tag(self) -> UpdateManifest:
        if self.tag != f"v{self.version}":
            raise ValueError("Release tag does not match version")
        previous: ReleaseCompatibility = self
        for bridge in self.compatible_releases:
            minimum = Version(previous.min_upgrade_version)
            if not previous.accepts(Version(bridge.version)) or Version(bridge.min_upgrade_version) >= minimum:
                raise ValueError("Invalid upgrade chain")
            previous = bridge
        return self


class PackageManifest(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    schema_version: Literal[1]
    version: str
    tag: str
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    updater_protocol: int = Field(ge=1)
    executable: str
    managed_entries: list[str] = Field(min_length=1)

    @field_validator("managed_entries")
    @classmethod
    def validate_managed_entries(cls, entries: list[str]) -> list[str]:
        unique_entries = list(dict.fromkeys(entries))
        for entry in unique_entries:
            if entry.lower() in {"data", "logs"} or not is_safe_filename_segment(entry):
                raise ValueError(f"Unsafe managed entry: {entry!r}")
        return unique_entries

    @model_validator(mode="after")
    def validate_package(self) -> PackageManifest:
        try:
            Version(self.version)
        except InvalidVersion as exc:
            raise ValueError(f"Invalid package version: {self.version}") from exc
        if self.tag != f"v{self.version}":
            raise ValueError("Package tag does not match version")
        if self.executable not in self.managed_entries:
            raise ValueError("Package executable is not a managed entry")
        return self


class GitHubReleaseAsset(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    name: str
    browser_download_url: str
    size: int = Field(ge=0)
    state: str


class GitHubRelease(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    tag_name: str
    html_url: str
    draft: bool
    prerelease: bool
    body: str | None = None
    assets: list[GitHubReleaseAsset]


@dataclass(frozen=True)
class UpdateInfo:
    manifest: UpdateManifest
    asset: ReleaseAssetSpec
    asset_url: str
    release_url: str
    release_notes: str
    latest_version: str


@dataclass(frozen=True)
class PreparedUpdate:
    info: UpdateInfo
    archive_path: Path
    payload_dir: Path
    package_manifest: PackageManifest


def current_platform_key() -> str:
    os_name = {"win32": "windows", "linux": "linux"}.get(sys.platform)
    if os_name is None:
        raise UpdateError(f"Unsupported update platform: {sys.platform}")

    machine = platform.machine().lower()
    architecture = {
        "amd64": "x86_64",
        "x86_64": "x86_64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }.get(machine)
    if architecture is None:
        raise UpdateError(f"Unsupported update architecture: {machine}")
    return f"{os_name}-{architecture}"


def expected_executable_name() -> str:
    return f"{APP_NAME}.exe" if sys.platform == "win32" else APP_NAME
