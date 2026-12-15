lazy from collections.abc import Generator
lazy from urllib.parse import quote, urlsplit

lazy from packaging.version import InvalidVersion, Version

lazy from app.const import REPOSITORY_API_URL
lazy from app.version import BuildInfo

lazy from .model import (
    GitHubRelease,
    ReleaseCompatibility,
    UpdateError,
    UpdateInfo,
    UpdateManifest,
    UpdatePathError,
    UpdateProtocolError,
    current_platform_key,
)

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


def _require_https_url(url: str, *, label: str, allowed_hosts: frozenset[str] | None = None) -> str:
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
        raise UpdateError(f"Invalid or untrusted {label} URL")
    return url


def validate_url(url: str) -> str:
    return _require_https_url(url, label="update", allowed_hosts=TRUSTED_GITHUB_HOSTS)


def select_update_target(local: Version, manifest: UpdateManifest) -> ReleaseCompatibility | None:
    if local >= Version(manifest.version):
        return None
    if manifest.accepts(local):
        return manifest
    for bridge in manifest.compatible_releases:
        if bridge.accepts(local):
            return bridge
    raise UpdatePathError(f"No upgrade path from {local} to {manifest.version}")


def validate_target(local: BuildInfo, manifest: UpdateManifest) -> None:
    if not manifest.accepts(Version(local.version)):
        raise UpdatePathError(f"Cannot upgrade directly from {local.version} to {manifest.version}")
    if manifest.updater_protocol > local.updater_protocol:
        raise UpdateProtocolError(
            f"Release requires updater protocol {manifest.updater_protocol}; local protocol is {local.updater_protocol}"
        )


def _release(endpoint: str) -> Generator[str, bytes, GitHubRelease]:
    raw_release = yield f"{REPOSITORY_API_URL}/releases/{endpoint}"
    release = GitHubRelease.model_validate_json(raw_release)
    _require_https_url(release.html_url, label="release page")
    return release


def _fetch_release(endpoint: str) -> Generator[str, bytes, tuple[GitHubRelease, UpdateManifest]]:
    release = yield from _release(endpoint)
    if release.draft or release.prerelease:
        raise UpdateError("Release is not a stable published release")

    manifest_asset = next((asset for asset in release.assets if asset.name == MANIFEST_ASSET_NAME), None)
    if manifest_asset is None or manifest_asset.state != "uploaded":
        raise UpdateError("Release update manifest is missing")
    if manifest_asset.size > MAX_METADATA_BYTES:
        raise UpdateError("Release update manifest exceeds maximum allowed size")
    raw_manifest = yield validate_url(manifest_asset.browser_download_url)
    manifest = UpdateManifest.model_validate_json(raw_manifest)
    if manifest.tag != release.tag_name:
        raise UpdateError("Release tag does not match update manifest")
    return release, manifest


def check_release(local: BuildInfo) -> Generator[str, bytes, UpdateInfo | None]:
    try:
        installed = Version(local.version)
    except InvalidVersion as exc:
        raise UpdateError(f"Invalid local version: {local.version}") from exc

    release, latest = yield from _fetch_release("latest")
    target = select_update_target(installed, latest)
    if target is None:
        return None
    manifest = latest
    if target.version != latest.version:
        release, manifest = yield from _fetch_release(f"tags/v{target.version}")
        if manifest.version != target.version or manifest.min_upgrade_version != target.min_upgrade_version:
            raise UpdateError("Release does not match the upgrade index")
    validate_target(local, manifest)

    platform_key = current_platform_key()
    asset_spec = manifest.assets.get(platform_key)
    if asset_spec is None:
        raise UpdateError(f"Release does not contain an asset for {platform_key}")

    release_asset = next((asset for asset in release.assets if asset.name == asset_spec.name), None)
    if release_asset is None or release_asset.state != "uploaded":
        raise UpdateError(f"Release asset is missing: {asset_spec.name}")
    if release_asset.size != asset_spec.size:
        raise UpdateError(f"Release asset size does not match manifest: {asset_spec.name}")

    return UpdateInfo(
        manifest=manifest,
        asset=asset_spec,
        asset_url=validate_url(release_asset.browser_download_url),
        release_url=release.html_url,
        release_notes=release.body or "",
        latest_version=latest.version,
    )


def release_notes(version: str) -> Generator[str, bytes, tuple[str, str]]:
    tag = version.strip().removeprefix("v")
    if not tag or tag in {".", ".."}:
        raise UpdateError(f"Invalid release tag: {version!r}")
    release = yield from _release(f"tags/v{quote(tag, safe='')}")
    return release.body or "", release.html_url
