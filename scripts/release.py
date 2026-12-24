import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from packaging.version import Version
from pydantic import Field, ValidationError, model_validator

from app.const import UPDATER_NAME
from app.update.container import UpdateDataIndex, decode_index
from app.update.errors import IncrementalError, UpdateError
from app.update.helper import HelperBuildInfo, HelperDigest
from app.update.model import (
    STABLE_VERSION,
    UPDATE_DATA_NAME,
    ReleaseAssetSpec,
    ReleaseCompatibility,
    UpdateManifest,
)
from app.version import UPDATER_PROTOCOL
from scripts.update_data import UpdateDataBaseline, generate_update_data
lazy from scripts import update_history

BASELINE = Version("0.2.0")
APP_NAME = "wplace-auto-painter"
PLATFORM_SUFFIXES = {
    "windows-x86_64": ".zip",
    "linux-x86_64": ".tar.gz",
}

UPLOAD_ATTEMPTS = 3
UPLOAD_TIMEOUT_SECONDS = 120
UPLOAD_RETRY_DELAY_SECONDS = 10
MAX_BASELINE_RELEASES = 10
HISTORY_BUDGET_SECONDS = 300
OPTIONAL_HISTORY_ERRORS = (
    UpdateError,
    IncrementalError,
    RuntimeError,
    TypeError,
    ValueError,
    OSError,
    subprocess.SubprocessError,
)


@dataclass(frozen=True)
class ReleaseAsset:
    path: Path
    size: int
    digest: str


class ReleaseUploadError(RuntimeError):
    pass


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
    declaration = parse_declaration(ROOT.joinpath("pyproject.toml").read_text("utf-8"), current=True)
    if declaration is None:
        raise ValueError("Missing [tool.wplace.update] declaration")
    return declaration


def _check_declaration(_args: argparse.Namespace) -> None:
    try:
        read_declaration()
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"Invalid update declaration in pyproject.toml: {exc}") from None


def read_project_version() -> str:
    return read_declaration().version


def read_required_updater_protocol() -> int:
    return read_declaration().required_updater_protocol


def write_github_output(path: Path | None, **values: str) -> None:
    if path is None:
        return
    with path.open("a", encoding="utf-8") as file:
        for name, value in values.items():
            file.write(f"{name}={value}\n")


def build_info(args: argparse.Namespace) -> None:
    version = read_project_version()
    expected_tag = f"v{version}"
    tag = args.tag or expected_tag
    if tag != expected_tag:
        raise ValueError(f"Tag {tag!r} does not match project version {version!r}")
    write_github_output(args.github_output, version=version, tag=tag)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def run_gh(
    *arguments: str,
    check: bool = True,
    capture_output: bool = False,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("gh")
    if executable is None:
        raise RuntimeError("GitHub CLI is unavailable")
    return subprocess.run(  # noqa: S603
        [executable, *arguments],
        check=check,
        capture_output=capture_output,
        text=True,
        timeout=update_history.limit_timeout(timeout) if timeout is not None else None,
    )


def read_release(tag: str) -> dict[str, object] | None:
    process = run_gh(
        "release",
        "view",
        tag,
        "--json",
        "tagName,isDraft,isPrerelease,assets,uploadUrl",
        check=False,
        capture_output=True,
        timeout=30,
    )
    if process.returncode != 0:
        message = (process.stderr or "").strip()
        if "release not found" in message.lower():
            return None
        raise RuntimeError(f"Unable to inspect release {tag}: {message or 'unknown GitHub CLI error'}")

    release = json.loads(process.stdout)
    if not isinstance(release, dict):
        raise TypeError("GitHub release metadata must be an object")
    return release


def get_release_assets(assets_dir: Path) -> list[ReleaseAsset]:
    version = read_project_version()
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


def get_remote_release_asset(name: str, release: dict[str, object]) -> dict[str, object] | None:
    remote_assets = release.get("assets")
    if not isinstance(remote_assets, list):
        raise TypeError("GitHub release assets must be a list")
    return next(
        (remote for remote in remote_assets if isinstance(remote, dict) and remote.get("name") == name),
        None,
    )


def release_asset_matches(asset: ReleaseAsset, release: dict[str, object]) -> bool:
    remote = get_remote_release_asset(asset.path.name, release)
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
    release = read_release(tag)
    if release is None:
        print(f"Creating draft release: {tag}", flush=True)
        run_gh("release", "create", tag, "--draft", "--verify-tag", "--generate-notes", "--title", tag, timeout=30)
        return
    if release.get("isDraft") is not True:
        raise RuntimeError(f"Published release already exists: {tag}")
    print(f"Reusing existing draft release: {tag}", flush=True)


def upload_release_asset(tag: str, asset: ReleaseAsset) -> None:
    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        release = read_release(tag)
        if release is None:
            raise RuntimeError(f"Draft release disappeared during upload: {tag}")
        if release_asset_matches(asset, release):
            print(f"Release asset already verified: {asset.path.name}", flush=True)
            return

        remote = get_remote_release_asset(asset.path.name, release)
        if remote is not None:
            run_gh("release", "delete-asset", tag, asset.path.name, "--yes", timeout=30)
            release = read_release(tag)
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
            release = read_release(tag)
            if release is not None and release_asset_matches(asset, release):
                print(f"Release asset uploaded and verified: {asset.path.name}", flush=True)
                return
            print(f"Uploaded asset metadata does not match: {asset.path.name}", file=sys.stderr, flush=True)

        if attempt < UPLOAD_ATTEMPTS:
            time.sleep(attempt * UPLOAD_RETRY_DELAY_SECONDS)

    raise RuntimeError(f"Release asset upload exhausted retries: {asset.path.name}")


def verify_release_assets(tag: str, assets: list[ReleaseAsset]) -> None:
    release = read_release(tag)
    if release is None:
        raise RuntimeError(f"Draft release is missing: {tag}")
    mismatches = [asset.path.name for asset in assets if not release_asset_matches(asset, release)]
    if mismatches:
        raise RuntimeError(f"Release asset verification failed: {', '.join(mismatches)}")
    for asset in assets:
        print(f"Release asset verified: {asset.path.name}", flush=True)


def publish_release(args: argparse.Namespace) -> None:
    declaration = read_declaration()
    version = declaration.version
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
    if manifest.commit != tag_commit(args.tag):
        raise ValueError("Release commit does not match tag")
    if (
        manifest.min_upgrade_version != declaration.min_upgrade_version
        or manifest.updater_protocol != declaration.required_updater_protocol
    ):
        raise ValueError("Manifest does not match update declaration")
    oldest = manifest.compatible_releases[-1] if manifest.compatible_releases else manifest
    if Version(oldest.min_upgrade_version) > BASELINE:
        raise ValueError(f"Broken upgrade chain: missing coverage from {BASELINE}")
    prepare_draft_release(args.tag)
    for asset in assets:
        upload_release_asset(args.tag, asset)
    verify_release_assets(args.tag, assets)
    run_gh("release", "edit", args.tag, "--draft=false", "--latest", timeout=30)


def run_git(*arguments: str) -> str:
    executable = shutil.which("git")
    if executable is None:
        raise RuntimeError("Git is unavailable")
    return subprocess.run(  # noqa: S603
        [executable, *arguments],
        cwd=ROOT,
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=update_history.limit_timeout(30),
    ).stdout.strip()


def tag_commit(tag: str) -> str:
    return run_git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")


def read_eligible_release(tag: str, candidate: UpdateDeclaration) -> tuple[dict[str, object], UpdateManifest] | None:
    release = read_release(tag)
    if (
        release is None
        or release.get("tagName") != tag
        or release.get("isDraft") is not False
        or release.get("isPrerelease") is not False
    ):
        return None
    remote = get_remote_release_asset("update-manifest.json", release)
    if remote is None or remote.get("state") != "uploaded":
        return None
    download = run_gh(
        "release",
        "download",
        tag,
        "--pattern",
        "update-manifest.json",
        "--output",
        "-",
        capture_output=True,
        timeout=30,
    )
    try:
        manifest = UpdateManifest.model_validate_json(download.stdout, strict=True)
    except ValidationError:
        return None
    if (
        manifest.tag != tag
        or manifest.version != candidate.version
        or manifest.min_upgrade_version != candidate.min_upgrade_version
        or manifest.updater_protocol != candidate.required_updater_protocol
        or manifest.commit != tag_commit(tag)
    ):
        return None
    for platform, suffix in PLATFORM_SUFFIXES.items():
        asset = manifest.assets.get(platform)
        if asset is None or asset.name != f"{APP_NAME}-{tag}-{platform}{suffix}":
            return None
        remote_asset = get_remote_release_asset(asset.name, release)
        if remote_asset is None or remote_asset.get("state") != "uploaded" or remote_asset.get("size") != asset.size:
            return None
        if remote_asset.get("digest") not in (None, f"sha256:{asset.sha256}"):
            return None
    return release, manifest


def bridge_available(candidate: UpdateDeclaration) -> bool:
    return read_eligible_release(f"v{candidate.version}", candidate) is not None


def compatible_releases(current: UpdateDeclaration) -> list[ReleaseCompatibility]:
    minimum = Version(current.min_upgrade_version)
    if minimum <= BASELINE:
        return []

    tags = run_git("tag", "--merged", f"refs/tags/v{current.version}", "--list", "v*")
    versions = (
        Version(tag[1:]) for tag in tags.splitlines() if tag.startswith("v") and re.fullmatch(STABLE_VERSION, tag[1:])
    )
    target = Version(current.version)
    bridges: list[ReleaseCompatibility] = []
    for version in sorted(versions, reverse=True):
        if version < minimum:
            break
        if version >= target:
            continue
        tag = f"v{version}"
        try:
            candidate = parse_declaration(run_git("show", f"refs/tags/{tag}:pyproject.toml"))
        except (TypeError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"Skipping unusable declaration for {tag}: {exc}", file=sys.stderr)
            continue
        if candidate is None or candidate.version != str(version) or Version(candidate.min_upgrade_version) >= minimum:
            continue
        if not bridge_available(candidate):
            print(f"Skipping unavailable bridge {tag}", file=sys.stderr)
            continue
        bridges.append(
            ReleaseCompatibility(version=candidate.version, min_upgrade_version=candidate.min_upgrade_version)
        )
        minimum = Version(candidate.min_upgrade_version)
        if minimum <= BASELINE:
            return bridges
    raise RuntimeError(f"Broken upgrade chain: no available bridge from {BASELINE} to {minimum}")


def fetch_update_data_index(tag: str, manifest: UpdateManifest) -> UpdateDataIndex:
    return update_history.fetch_update_data_index(tag, manifest, run_gh)


def collect_update_data_baselines(current: UpdateDeclaration) -> list[UpdateDataBaseline]:
    with update_history.deadline.set(time.monotonic() + HISTORY_BUDGET_SECONDS):
        return _collect_baselines(current)


def _collect_baselines(current: UpdateDeclaration) -> list[UpdateDataBaseline]:
    try:
        tags = run_git("tag", "--merged", f"refs/tags/v{current.version}", "--list", "v*")
    except OPTIONAL_HISTORY_ERRORS as exc:
        print(f"Skipping unavailable release tag history: {type(exc).__name__}", file=sys.stderr)
        return []
    target = Version(current.version)
    minimum = Version(current.min_upgrade_version)
    versions = sorted(
        (
            Version(tag[1:])
            for tag in tags.splitlines()
            if tag.startswith("v") and re.fullmatch(STABLE_VERSION, tag[1:])
        ),
        reverse=True,
    )
    candidates: list[tuple[str, UpdateDeclaration]] = []
    # Only a known ineligible declaration can pass the 60% budget to an older tag.
    previous_tag: str | None = None
    for version in versions:
        if version >= target:
            continue
        if version < minimum:
            break
        if update_history.expired():
            break
        tag = f"v{version}"
        try:
            source = run_git("show", f"refs/tags/{tag}:pyproject.toml")
        except OPTIONAL_HISTORY_ERRORS as exc:
            previous_tag = previous_tag or tag
            print(f"Skipping unreadable declaration for {tag}: {type(exc).__name__}", file=sys.stderr)
            continue
        try:
            candidate = parse_declaration(source)
        except (TypeError, ValueError) as exc:
            print(f"Skipping unusable declaration for {tag}: {type(exc).__name__}", file=sys.stderr)
            continue
        if candidate is None or candidate.version != str(version):
            continue
        previous_tag = previous_tag or tag
        candidates.append((tag, candidate))
        if len(candidates) >= MAX_BASELINE_RELEASES:
            break

    baselines: list[UpdateDataBaseline] = []
    for tag, candidate in candidates:
        if update_history.expired():
            print("Optional release history budget exhausted", file=sys.stderr)
            break
        try:
            published = read_eligible_release(tag, candidate)
        except OPTIONAL_HISTORY_ERRORS as exc:
            print(f"Skipping unavailable release history for {tag}: {type(exc).__name__}", file=sys.stderr)
            continue
        if published is None:
            print(f"Skipping unavailable release {tag}", file=sys.stderr)
            continue
        release, manifest = published
        spec = manifest.update_data
        if spec is None or not spec.supported:
            print(f"Skipping historical release without update data: {tag}", file=sys.stderr)
            continue
        remote = get_remote_release_asset(spec.name, release)
        if (
            remote is None
            or remote.get("state") != "uploaded"
            or remote.get("size") != spec.size
            or remote.get("digest") not in (None, f"sha256:{spec.sha256}")
        ):
            print(f"Skipping release with unavailable update data: {tag}", file=sys.stderr)
            continue
        try:
            index = fetch_update_data_index(tag, manifest)
        except OPTIONAL_HISTORY_ERRORS as exc:
            print(f"Skipping unreadable update data for {tag}: {type(exc).__name__}", file=sys.stderr)
            continue
        baselines.append(UpdateDataBaseline(index=index, previous=tag == previous_tag))
    return baselines


def build_manifest(args: argparse.Namespace) -> None:
    declaration = read_declaration()
    version = declaration.version
    if args.tag != f"v{version}":
        raise ValueError(f"Tag {args.tag!r} does not match project version {version!r}")
    commit = args.commit.lower()
    if len(commit) != 40 or any(char not in "0123456789abcdef" for char in commit):
        raise ValueError("Invalid release commit")

    if commit != tag_commit(args.tag):
        raise ValueError("Release commit does not match tag")

    assets: dict[str, ReleaseAssetSpec] = {}
    for platform_key, suffix in PLATFORM_SUFFIXES.items():
        name = f"{APP_NAME}-v{version}-{platform_key}{suffix}"
        path = args.assets_dir / name
        if not path.is_file():
            raise FileNotFoundError(f"Release asset is missing: {path}")
        assets[platform_key] = ReleaseAssetSpec(name=name, size=path.stat().st_size, sha256=sha256_file(path))

    compatible = compatible_releases(declaration)
    baselines = collect_update_data_baselines(declaration)
    update_data = generate_update_data(
        version=version,
        commit=commit,
        archives={platform_key: args.assets_dir / spec.name for platform_key, spec in assets.items()},
        baselines=baselines,
        output_dir=args.assets_dir,
    )
    print(f"Generated {UPDATE_DATA_NAME}: {update_data.size} bytes", flush=True)

    manifest = UpdateManifest(
        schema_version=1,
        version=version,
        tag=args.tag,
        commit=commit,
        updater_protocol=declaration.required_updater_protocol,
        min_upgrade_version=declaration.min_upgrade_version,
        compatible_releases=compatible,
        assets=assets,
        update_data=update_data,
    )
    args.output.write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")


def _verify_archived_helper(path: Path) -> HelperDigest:
    assets = f"{APP_NAME}/_internal/app/assets"
    metadata = f"{assets}/build_info.json"
    helper = f"{assets}/updater/{UPDATER_NAME}"
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            expected = HelperBuildInfo.model_validate_json(archive.read(metadata)).update_helper
            with archive.open(f"{helper}.exe") as stream:
                actual = HelperDigest.from_stream(stream)
    else:
        expected = actual = None
        # Read the compressed tar once, regardless of which file appears first.
        with tarfile.open(path, "r|gz") as archive:
            for member in archive:
                if member.name not in {metadata, helper}:
                    continue
                if not member.isfile():
                    raise ValueError(f"Expected a regular file: {member.name}")
                stream = archive.extractfile(member)
                if stream is None:
                    raise ValueError(f"Cannot read {member.name}")
                with stream:
                    if member.name == metadata:
                        expected = HelperBuildInfo.model_validate_json(stream.read()).update_helper
                    else:
                        if not member.mode & 0o100:
                            raise ValueError("Packaged update helper is not executable")
                        actual = HelperDigest.from_stream(stream)
                if expected is not None and actual is not None:
                    break
    if actual is None or actual != expected:
        raise ValueError("Packaged update helper does not match build_info.json")
    return actual


def package_asset(args: argparse.Namespace) -> None:
    version = read_project_version()
    suffix = PLATFORM_SUFFIXES.get(args.platform)
    if suffix is None:
        raise ValueError(f"Unsupported release platform: {args.platform}")

    package_manifest_path = args.bundle_dir / "package-manifest.json"
    package_manifest = json.loads(package_manifest_path.read_text("utf-8"))
    if package_manifest.get("version") != version:
        raise ValueError("Package manifest version does not match project version")
    managed_entries = package_manifest.get("managed_entries")
    if not isinstance(managed_entries, list) or not all(isinstance(entry, str) for entry in managed_entries):
        raise TypeError("Package manifest managed_entries must be a string list")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    asset_name = f"{APP_NAME}-v{version}-{args.platform}{suffix}"
    asset_path = args.output_dir / asset_name
    if suffix == ".zip":
        with zipfile.ZipFile(asset_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for entry in managed_entries:
                source = args.bundle_dir / entry
                if source.is_dir():
                    for path in sorted(source.rglob("*")):
                        if path.is_file():
                            archive.write(path, Path(APP_NAME) / path.relative_to(args.bundle_dir))
                elif source.is_file():
                    archive.write(source, Path(APP_NAME) / entry)
                else:
                    raise FileNotFoundError(f"Managed package entry is missing: {source}")
    else:
        with tarfile.open(asset_path, "w:gz") as archive:
            archive.dereference = True
            for entry in managed_entries:
                source = args.bundle_dir / entry
                if not source.exists():
                    raise FileNotFoundError(f"Managed package entry is missing: {source}")
                archive.add(source, arcname=Path(APP_NAME) / entry, recursive=True)

    helper = _verify_archived_helper(asset_path)
    write_github_output(
        args.github_output, asset_name=asset_name, asset_path=str(asset_path), helper_sha256=helper.sha256
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("check-declaration").set_defaults(handler=_check_declaration)

    info_parser = subparsers.add_parser("build-info")
    info_parser.add_argument("--tag", default="")
    info_parser.add_argument("--github-output", type=Path, default=os.getenv("GITHUB_OUTPUT"))
    info_parser.set_defaults(handler=build_info)

    manifest_parser = subparsers.add_parser("build-manifest")
    manifest_parser.add_argument("--assets-dir", type=Path, required=True)
    manifest_parser.add_argument("--tag", required=True)
    manifest_parser.add_argument("--commit", required=True)
    manifest_parser.add_argument("--output", type=Path, required=True)
    manifest_parser.set_defaults(handler=build_manifest)

    package_parser = subparsers.add_parser("package")
    package_parser.add_argument("--bundle-dir", type=Path, required=True)
    package_parser.add_argument("--platform", required=True)
    package_parser.add_argument("--output-dir", type=Path, required=True)
    package_parser.add_argument("--github-output", type=Path, default=os.getenv("GITHUB_OUTPUT"))
    package_parser.set_defaults(handler=package_asset)

    publish_parser = subparsers.add_parser("publish-release")
    publish_parser.add_argument("--assets-dir", type=Path, required=True)
    publish_parser.add_argument("--tag", required=True)
    publish_parser.set_defaults(handler=publish_release)

    return parser.parse_args()


def main() -> int:
    args = parse_args()
    args.handler(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
