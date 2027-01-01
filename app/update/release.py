from collections.abc import Generator
from dataclasses import dataclass, field
from typing import Literal
lazy from urllib.parse import quote, urlsplit

lazy from packaging.version import InvalidVersion, Version

lazy from app.const import REPOSITORY_API_URL
lazy from app.version import BuildInfo

lazy from .compatibility import select_update_target, validate_target
lazy from .errors import UpdateError, UpdateErrorCode
lazy from .model import GitHubRelease, UpdateInfo, UpdateManifest, current_platform_key

type _ReleaseStage = Literal["latest", "target_release", "installed_notes", "publication"]


@dataclass(frozen=True, slots=True)
class ReleaseRequest:
    stage: _ReleaseStage | Literal["manifest", "target_manifest"]
    url: str = field(repr=False)


type ReleaseWorkflow[T] = Generator[ReleaseRequest, bytes, T]

API_VERSION = "2026-03-10"
MANIFEST_ASSET_NAME = "update-manifest.json"
MAX_METADATA_BYTES = 4 * 1024 * 1024
TRUSTED_GITHUB_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)


def _require_https_url(url: str, *, allowed_hosts: frozenset[str] | None = None) -> str:
    # Never echo credentials or signed download URLs in diagnostics.
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme == "https"
            and parsed.hostname
            and parsed.username is None
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in url)
            and (allowed_hosts is None or parsed.hostname in allowed_hosts)
        )
    except ValueError:
        valid = False
    if not valid:
        raise UpdateErrorCode.INVALID_URL.error()
    return url


def validate_url(url: str) -> str:
    return _require_https_url(url, allowed_hosts=TRUSTED_GITHUB_HOSTS)


def _release(endpoint: str, stage: _ReleaseStage) -> ReleaseWorkflow[GitHubRelease]:
    raw_release = yield ReleaseRequest(stage, f"{REPOSITORY_API_URL}/releases/{endpoint}")
    try:
        release = GitHubRelease.model_validate_json(raw_release)
    except ValueError:
        # Validation errors can include signed URLs from the response body.
        raise UpdateErrorCode.INVALID_MANIFEST.error() from None
    _require_https_url(release.html_url)
    return release


def _fetch_release(endpoint: str) -> ReleaseWorkflow[tuple[GitHubRelease, UpdateManifest]]:
    latest = endpoint == "latest"
    release = yield from _release(endpoint, "latest" if latest else "target_release")
    if release.draft or release.prerelease:
        raise UpdateErrorCode.INVALID_MANIFEST.error()

    manifest_asset = next((asset for asset in release.assets if asset.name == MANIFEST_ASSET_NAME), None)
    if manifest_asset is None or manifest_asset.state != "uploaded":
        raise UpdateErrorCode.ASSET_MISSING.error()
    if manifest_asset.size > MAX_METADATA_BYTES:
        raise UpdateErrorCode.INVALID_MANIFEST.error()
    raw_manifest = yield ReleaseRequest(
        "manifest" if latest else "target_manifest", validate_url(manifest_asset.browser_download_url)
    )
    try:
        manifest = UpdateManifest.model_validate_json(raw_manifest)
    except ValueError:
        raise UpdateErrorCode.INVALID_MANIFEST.error() from None
    if manifest.tag != release.tag_name:
        raise UpdateErrorCode.INVALID_MANIFEST.error()
    return release, manifest


def check_release(local: BuildInfo) -> ReleaseWorkflow[UpdateInfo | None]:
    try:
        installed = Version(local.version)
    except InvalidVersion:
        raise UpdateErrorCode.LOCAL_BUILD_UNAVAILABLE.error() from None

    release, latest = yield from _fetch_release("latest")
    target = select_update_target(installed, latest)
    if target is None:
        return None
    manifest = latest
    if target.version != latest.version:
        release, manifest = yield from _fetch_release(f"tags/v{target.version}")
        if manifest.version != target.version or manifest.min_upgrade_version != target.min_upgrade_version:
            raise UpdateErrorCode.INVALID_MANIFEST.error()
    validate_target(local, manifest)

    platform_key = current_platform_key()
    asset_spec = manifest.assets.get(platform_key)
    if asset_spec is None:
        raise UpdateErrorCode.ASSET_MISSING.error()

    release_asset = next((asset for asset in release.assets if asset.name == asset_spec.name), None)
    if release_asset is None or release_asset.state != "uploaded":
        raise UpdateErrorCode.ASSET_MISSING.error()
    if release_asset.size != asset_spec.size:
        raise UpdateErrorCode.INVALID_MANIFEST.error()

    data = manifest.update_data
    data_url = None
    if data is not None and data.supported and local.commit:
        remote = next((asset for asset in release.assets if asset.name == data.name), None)
        if remote is not None and remote.state == "uploaded" and remote.size == data.size:
            try:
                data_url = validate_url(remote.browser_download_url)
            except UpdateError:
                # Never follow an untrusted optional asset URL, even on a valid release.
                data_url = None

    return UpdateInfo(
        manifest=manifest,
        asset=asset_spec,
        asset_url=validate_url(release_asset.browser_download_url),
        release_url=release.html_url,
        release_notes=release.body or "",
        latest_version=latest.version,
        update_data_url=data_url,
    )


def release_published(tag: str) -> ReleaseWorkflow[bool]:
    release = yield from _release(f"tags/{quote(tag, safe='')}", "publication")
    if release.tag_name != tag:
        raise UpdateErrorCode.INVALID_MANIFEST.error()
    return not release.draft and not release.prerelease


def release_notes(version: str) -> ReleaseWorkflow[tuple[str, str]]:
    tag = version.strip().removeprefix("v")
    if not tag or tag in {".", ".."}:
        raise UpdateErrorCode.INVALID_MANIFEST.error()
    release = yield from _release(f"tags/v{quote(tag, safe='')}", "installed_notes")
    return release.body or "", release.html_url
