import contextlib
lazy from collections.abc import Generator

lazy import httpx2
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


class ReleaseClient:
    def __init__(self, *, proxy: str | None = None) -> None:
        self._proxy = proxy

    def _client(self, *, trust_env: bool = True) -> httpx2.Client:
        try:
            return httpx2.Client(
                proxy=self._proxy,
                trust_env=trust_env,
                follow_redirects=True,
                timeout=httpx2.Timeout(30.0, connect=10.0),
                headers={
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": API_VERSION,
                    "User-Agent": "wplace-auto-painter-updater",
                },
            )
        except ImportError:
            if self._proxy is None and trust_env:
                return self._client(trust_env=False)
            raise

    @staticmethod
    def _fetch_release(client: httpx2.Client, endpoint: str) -> tuple[GitHubRelease, UpdateManifest]:
        response = client.get(f"{REPOSITORY_API_URL}/releases/{endpoint}")
        response.raise_for_status()
        release = GitHubRelease.model_validate(response.json())
        if release.draft or release.prerelease:
            raise UpdateError("Release is not a stable published release")

        manifest_asset = next((asset for asset in release.assets if asset.name == MANIFEST_ASSET_NAME), None)
        if manifest_asset is None or manifest_asset.state != "uploaded":
            raise UpdateError("Release update manifest is missing")
        manifest_response = client.get(manifest_asset.browser_download_url)
        manifest_response.raise_for_status()
        manifest = UpdateManifest.model_validate_json(manifest_response.content)
        if manifest.tag != release.tag_name:
            raise UpdateError("Release tag does not match update manifest")
        return release, manifest

    def check(self, local: BuildInfo) -> UpdateInfo | None:
        try:
            installed = Version(local.version)
        except InvalidVersion as exc:
            raise UpdateError(f"Invalid local version: {local.version}") from exc

        with self._client() as client:
            release, latest = self._fetch_release(client, "latest")
            target = select_update_target(installed, latest)
            if target is None:
                return None
            manifest = latest
            if target.version != latest.version:
                release, manifest = self._fetch_release(client, f"tags/v{target.version}")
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
            asset_url=release_asset.browser_download_url,
            release_url=release.html_url,
            release_notes=release.body or "",
            latest_version=latest.version,
        )

    def fetch_release_notes(self, tag: str) -> tuple[str, str]:
        with self._client() as client:
            response = client.get(f"{REPOSITORY_API_URL}/releases/tags/{tag}")
            response.raise_for_status()
            release = GitHubRelease.model_validate(response.json())
        return release.body or "", release.html_url

    @contextlib.contextmanager
    def stream_download(self, info: UpdateInfo) -> Generator[httpx2.Response]:
        with self._client() as client, client.stream("GET", info.asset_url) as response:
            response.raise_for_status()
            yield response
