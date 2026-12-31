import platform
import re
import sys
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Final, Literal

from pydantic import BaseModel, Field, ValidationError, ValidatorFunctionWrapHandler, field_validator, model_validator
lazy from packaging.version import InvalidVersion, Version

from app.i18n import TranslatableEnum
lazy from app.const import APP_NAME

from .errors import UpdateErrorCode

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


class DownloadPhase(TranslatableEnum, tr_prefix="update.phase"):
    INDEX = "index"
    PAYLOAD = "payload"
    FULL = "full"


UPDATE_DATA_NAME = "update-data.bin"
UPDATE_DATA_FORMAT: Final = 1
MAX_INDEX_SIZE = 4 * 1024 * 1024


class DigestSpec(BaseModel):
    size: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReleaseAssetSpec(DigestSpec):
    name: str = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def validate_name(cls, name: str) -> str:
        if not is_safe_filename_segment(name):
            raise ValueError(f"Unsafe release asset name: {name!r}")
        return name


class UpdateDataSpec(ReleaseAssetSpec):
    format: int = Field(ge=1)
    index: DigestSpec

    @property
    def supported(self) -> bool:
        return (
            self.name == UPDATE_DATA_NAME
            and self.format == UPDATE_DATA_FORMAT
            and self.index.size <= min(MAX_INDEX_SIZE, self.size)
        )


STABLE_VERSION = r"^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}$"


class ReleaseCompatibility(BaseModel):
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
    update_data: UpdateDataSpec | None = None

    @field_validator("update_data", mode="wrap")
    @classmethod
    def optional_update_data(cls, value: object, handler: ValidatorFunctionWrapHandler) -> UpdateDataSpec | None:
        # A malformed or future extension must not invalidate the mandatory upgrade chain.
        try:
            return handler(value)
        except ValidationError:
            return None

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
    schema_version: Literal[1]
    version: str
    tag: str
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    updater_protocol: int = Field(ge=1)
    executable: str
    managed_entries: list[str] = Field(min_length=1)

    def matches_release(self, manifest: UpdateManifest, executable: str) -> bool:
        return (
            self.version == manifest.version
            and self.tag == manifest.tag
            and self.commit == manifest.commit
            and self.updater_protocol == manifest.updater_protocol
            and self.executable == executable
        )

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
    name: str
    browser_download_url: str
    size: int = Field(ge=0)
    state: str


class GitHubRelease(BaseModel):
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
    update_data_url: str | None = None


@dataclass(frozen=True)
class PreparedUpdate:
    info: UpdateInfo
    archive_path: Path | None
    payload_dir: Path
    package_manifest: PackageManifest


def current_platform_key() -> str:
    os_name = {"win32": "windows", "linux": "linux"}.get(sys.platform)
    if os_name is None:
        raise UpdateErrorCode.PLATFORM_UNSUPPORTED.error()

    machine = platform.machine().lower()
    architecture = {
        "amd64": "x86_64",
        "x86_64": "x86_64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }.get(machine)
    if architecture is None:
        raise UpdateErrorCode.PLATFORM_UNSUPPORTED.error()
    return f"{os_name}-{architecture}"


def expected_executable_name(platform_key: str | None = None) -> str:
    if platform_key is None:
        platform_key = current_platform_key()
    return f"{APP_NAME}.exe" if platform_key.startswith("windows-") else APP_NAME
