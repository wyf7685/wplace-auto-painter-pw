import contextlib
lazy from collections.abc import Generator
lazy from urllib.parse import quote, urlsplit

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


def _read_bounded(client: httpx2.Client, url: str, *, limit: int = MAX_METADATA_BYTES) -> bytes:
    with client.stream("GET", url) as response:
        response.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > limit:
                raise UpdateError(f"Update metadata response exceeded {limit} bytes")
            chunks.append(chunk)
        return b"".join(chunks)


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
    def __init__(
        self,
        *,
        proxy: str | None = None,
        allowed_hosts: frozenset[str] = TRUSTED_GITHUB_HOSTS,
    ) -> None:
        self._proxy = proxy
        self._allowed_hosts = allowed_hosts

    def _validate_redirect(self, response: httpx2.Response) -> None:
        if not response.has_redirect_location:
            return
        location = response.headers.get("Location", "")
        target = response.request.url.join(location)
        _require_https_url(str(target), label="update redirect", allowed_hosts=self._allowed_hosts)

    def _client(self) -> httpx2.Client:
        return httpx2.Client(
            proxy=self._proxy,
            follow_redirects=True,
            timeout=httpx2.Timeout(30.0, connect=10.0),
            event_hooks={"response": [self._validate_redirect]},
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": "wplace-auto-painter-updater",
            },
        )

    def _fetch_release(self, client: httpx2.Client, endpoint: str) -> tuple[GitHubRelease, UpdateManifest]:
        raw_release = _read_bounded(client, f"{REPOSITORY_API_URL}/releases/{endpoint}")
        release = GitHubRelease.model_validate_json(raw_release)
        if release.draft or release.prerelease:
            raise UpdateError("Release is not a stable published release")
        _require_https_url(release.html_url, label="release page")

        manifest_asset = next((asset for asset in release.assets if asset.name == MANIFEST_ASSET_NAME), None)
        if manifest_asset is None or manifest_asset.state != "uploaded":
            raise UpdateError("Release update manifest is missing")
        if manifest_asset.size > MAX_METADATA_BYTES:
            raise UpdateError("Release update manifest exceeds maximum allowed size")
        manifest_url = _require_https_url(
            manifest_asset.browser_download_url,
            label="update manifest",
            allowed_hosts=self._allowed_hosts,
        )
        raw_manifest = _read_bounded(client, manifest_url)
        manifest = UpdateManifest.model_validate_json(raw_manifest)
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
        asset_url = _require_https_url(
            release_asset.browser_download_url,
            label="release asset",
            allowed_hosts=self._allowed_hosts,
        )

        return UpdateInfo(
            manifest=manifest,
            asset=asset_spec,
            asset_url=asset_url,
            release_url=release.html_url,
            release_notes=release.body or "",
            latest_version=latest.version,
        )

    def fetch_release_notes(self, tag: str) -> tuple[str, str]:
        safe_tag = quote(tag.strip(), safe="")
        if not safe_tag or safe_tag in {".", ".."}:
            raise UpdateError(f"Invalid release tag: {tag!r}")
        with self._client() as client:
            raw_release = _read_bounded(client, f"{REPOSITORY_API_URL}/releases/tags/{safe_tag}")
            release = GitHubRelease.model_validate_json(raw_release)
        return release.body or "", _require_https_url(release.html_url, label="release page")

    @contextlib.contextmanager
    def stream_download(self, info: UpdateInfo) -> Generator[httpx2.Response]:
        asset_url = _require_https_url(
            info.asset_url,
            label="release asset",
            allowed_hosts=self._allowed_hosts,
        )
        with self._client() as client, client.stream("GET", asset_url) as response:
            response.raise_for_status()
            yield response
