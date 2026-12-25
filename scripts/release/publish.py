import argparse
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
lazy import shutil
lazy import subprocess
lazy from urllib.parse import quote

from packaging.version import Version

from app.const import APP_NAME
from app.update.container import decode_index
from app.update.errors import IncrementalError
from app.update.model import UPDATE_DATA_NAME, UpdateManifest

from . import declaration, git, github
from .declaration import BASELINE
from .package import PLATFORM_SUFFIXES, sha256_file

UPLOAD_ATTEMPTS = 3
UPLOAD_TIMEOUT_SECONDS = 120
UPLOAD_RETRY_DELAY_SECONDS = 10


@dataclass(frozen=True)
class ReleaseAsset:
    path: Path
    size: int
    digest: str


class ReleaseUploadError(RuntimeError):
    pass


def get_release_assets(assets_dir: Path) -> list[ReleaseAsset]:
    version = declaration.read_project_version()
    paths = [
        assets_dir / f"{APP_NAME}-v{version}-{platform_key}{suffix}"
        for platform_key, suffix in PLATFORM_SUFFIXES.items()
    ]
    paths.append(assets_dir / "update-manifest.json")
    paths.append(assets_dir / UPDATE_DATA_NAME)

    assets: list[ReleaseAsset] = []
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(f"Release asset is missing: {path}")
        assets.append(ReleaseAsset(path, path.stat().st_size, f"sha256:{sha256_file(path)}"))
    return assets


def release_asset_matches(asset: ReleaseAsset, release: dict[str, object]) -> bool:
    remote = github.get_remote_release_asset(asset.path.name, release)
    return (
        remote is not None
        and remote.get("size") == asset.size
        and remote.get("digest") == asset.digest
        and remote.get("state") == "uploaded"
    )


def upload_release_asset_data(release: dict[str, object], asset: ReleaseAsset) -> None:
    upload_url = release.get("uploadUrl")
    if not isinstance(upload_url, str) or not upload_url:
        raise TypeError("GitHub release upload URL is unavailable")
    token = os.getenv("GH_TOKEN")
    if not token or any(ch in token for ch in ("\r", "\n", '"', "\\")):
        raise RuntimeError("GH_TOKEN is unavailable or malformed")
    executable = shutil.which("curl")
    if executable is None:
        raise RuntimeError("curl is unavailable")

    endpoint = f"{upload_url.partition('{')[0]}?name={quote(asset.path.name, safe='')}"
    process = subprocess.run(  # noqa: S603
        [
            executable,
            "--fail-with-body",
            "--silent",
            "--show-error",
            "--http1.1",
            "--connect-timeout",
            "30",
            "--max-time",
            str(UPLOAD_TIMEOUT_SECONDS),
            "--request",
            "POST",
            "--config",
            "-",
            "--header",
            "Accept: application/vnd.github+json",
            "--header",
            "X-GitHub-Api-Version: 2022-11-28",
            "--header",
            "Content-Type: application/octet-stream",
            "--data-binary",
            f"@{asset.path}",
            endpoint,
        ],
        input=f'header = "Authorization: Bearer {token}"\n',
        check=False,
        capture_output=True,
        text=True,
        timeout=UPLOAD_TIMEOUT_SECONDS + 30,
    )
    if process.returncode != 0:
        message = (process.stderr or process.stdout or "unknown curl error").strip()
        raise ReleaseUploadError(message)


def prepare_draft_release(tag: str) -> None:
    release = github.read_release(tag)
    if release is None:
        print(f"Creating draft release: {tag}", flush=True)
        github.run_gh(
            "release", "create", tag, "--draft", "--verify-tag", "--generate-notes", "--title", tag, timeout=30
        )
        return
    if release.get("isDraft") is not True:
        raise RuntimeError(f"Published release already exists: {tag}")
    print(f"Reusing existing draft release: {tag}", flush=True)


def upload_release_asset(tag: str, asset: ReleaseAsset) -> None:
    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        release = github.read_release(tag)
        if release is None:
            raise RuntimeError(f"Draft release disappeared during upload: {tag}")
        if release_asset_matches(asset, release):
            print(f"Release asset already verified: {asset.path.name}", flush=True)
            return

        remote = github.get_remote_release_asset(asset.path.name, release)
        if remote is not None:
            github.run_gh("release", "delete-asset", tag, asset.path.name, "--yes", timeout=30)
            release = github.read_release(tag)
            if release is None:
                raise RuntimeError(f"Draft release disappeared during upload: {tag}")

        print(f"Uploading {asset.path.name} (attempt {attempt}/{UPLOAD_ATTEMPTS})", flush=True)
        try:
            upload_release_asset_data(release, asset)
        except subprocess.TimeoutExpired:
            print(f"Release asset upload timed out: {asset.path.name}", file=sys.stderr, flush=True)
        except ReleaseUploadError as exc:
            print(f"Release asset upload failed: {asset.path.name}: {exc}", file=sys.stderr, flush=True)
        else:
            release = github.read_release(tag)
            if release is not None and release_asset_matches(asset, release):
                print(f"Release asset uploaded and verified: {asset.path.name}", flush=True)
                return
            print(f"Uploaded asset metadata does not match: {asset.path.name}", file=sys.stderr, flush=True)

        if attempt < UPLOAD_ATTEMPTS:
            time.sleep(attempt * UPLOAD_RETRY_DELAY_SECONDS)

    raise RuntimeError(f"Release asset upload exhausted retries: {asset.path.name}")


def verify_release_assets(tag: str, assets: list[ReleaseAsset]) -> None:
    release = github.read_release(tag)
    if release is None:
        raise RuntimeError(f"Draft release is missing: {tag}")
    mismatches = [asset.path.name for asset in assets if not release_asset_matches(asset, release)]
    if mismatches:
        raise RuntimeError(f"Release asset verification failed: {', '.join(mismatches)}")
    for asset in assets:
        print(f"Release asset verified: {asset.path.name}", flush=True)


def publish_release(args: argparse.Namespace) -> None:
    current = declaration.read_declaration()
    version = current.version
    if args.tag != f"v{version}":
        raise ValueError(f"Tag {args.tag!r} does not match project version {version!r}")

    assets = get_release_assets(args.assets_dir)
    manifest = UpdateManifest.model_validate_json((args.assets_dir / "update-manifest.json").read_bytes(), strict=True)
    if manifest.tag != args.tag or manifest.update_data is None or not manifest.update_data.supported:
        raise ValueError("Missing or incompatible update data in release manifest")
    by_name = {asset.path.name: asset for asset in assets}
    for platform, suffix in PLATFORM_SUFFIXES.items():
        if (
            platform not in manifest.assets
            or manifest.assets[platform].name != f"{APP_NAME}-{args.tag}-{platform}{suffix}"
        ):
            raise ValueError(f"Incorrect release asset for {platform}")
    for spec in (*manifest.assets.values(), manifest.update_data):
        asset = by_name.get(spec.name)
        if asset is None or asset.size != spec.size or asset.digest != f"sha256:{spec.sha256}":
            raise ValueError(f"Release asset does not match manifest: {spec.name}")
    with (args.assets_dir / UPDATE_DATA_NAME).open("rb") as stream:
        header = stream.read(manifest.update_data.index.size)
    try:
        index = decode_index(header, manifest)
    except IncrementalError as exc:
        raise ValueError(f"Invalid update data index: {exc}") from None
    if index.platforms.keys() != manifest.assets.keys():
        raise ValueError("Update data platforms do not match release assets")
    if manifest.commit != git.tag_commit(args.tag):
        raise ValueError("Release commit does not match tag")
    if (
        manifest.min_upgrade_version != current.min_upgrade_version
        or manifest.updater_protocol != current.required_updater_protocol
    ):
        raise ValueError("Manifest does not match update declaration")
    oldest = manifest.compatible_releases[-1] if manifest.compatible_releases else manifest
    if Version(oldest.min_upgrade_version) > BASELINE:
        raise ValueError(f"Broken upgrade chain: missing coverage from {BASELINE}")
    prepare_draft_release(args.tag)
    for asset in assets:
        upload_release_asset(args.tag, asset)
    verify_release_assets(args.tag, assets)
    github.run_gh("release", "edit", args.tag, "--draft=false", "--latest", timeout=30)
