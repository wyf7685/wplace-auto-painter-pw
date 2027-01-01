import hashlib
import json
from pathlib import Path
lazy import tarfile
lazy import zipfile

from app.const import APP_NAME, UPDATER_NAME
from app.update.helper import HelperBuildInfo, HelperDigest

from .declaration import read_project_version

PLATFORM_SUFFIXES = {
    "windows-x86_64": ".zip",
    "linux-x86_64": ".tar.gz",
}

_MANIFEST_NAME = "package-manifest.json"
_HELPER_PATH = f"_internal/app/assets/updater/{UPDATER_NAME}"
_MANIFEST_MEMBER = f"{APP_NAME}/{_MANIFEST_NAME}"
_HELPER_MEMBER = f"{APP_NAME}/{_HELPER_PATH}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_archived_helper(path: Path) -> HelperDigest:
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            expected = HelperBuildInfo.model_validate_json(archive.read(_MANIFEST_MEMBER)).update_helper
            with archive.open(f"{_HELPER_MEMBER}.exe") as stream:
                actual = HelperDigest.from_stream(stream)
    else:
        expected = actual = None
        # Read the compressed tar once, regardless of which file appears first.
        with tarfile.open(path, "r|gz") as archive:
            for member in archive:
                if member.name not in {_MANIFEST_MEMBER, _HELPER_MEMBER}:
                    continue
                if not member.isfile():
                    raise ValueError(f"Expected a regular file: {member.name}")
                stream = archive.extractfile(member)
                if stream is None:
                    raise ValueError(f"Cannot read {member.name}")
                with stream:
                    if member.name == _MANIFEST_MEMBER:
                        expected = HelperBuildInfo.model_validate_json(stream.read()).update_helper
                    else:
                        if not member.mode & 0o100:
                            raise ValueError("Packaged update helper is not executable")
                        actual = HelperDigest.from_stream(stream)
                if expected is not None and actual is not None:
                    break
    if actual is None or actual != expected:
        raise ValueError("Packaged update helper does not match package-manifest.json")
    return actual


def _exclude_helper(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    return None if member.name == _HELPER_MEMBER else member


def package_asset(bundle_dir: Path, platform: str, output_dir: Path) -> tuple[Path, HelperDigest]:
    version = read_project_version()
    suffix = PLATFORM_SUFFIXES.get(platform)
    if suffix is None:
        raise ValueError(f"Unsupported release platform: {platform}")

    package_manifest_path = bundle_dir / _MANIFEST_NAME
    package_manifest = json.loads(package_manifest_path.read_text("utf-8"))
    if package_manifest.get("version") != version:
        raise ValueError("Package manifest version does not match project version")
    managed_entries = package_manifest.get("managed_entries")
    if not isinstance(managed_entries, list) or not all(isinstance(entry, str) for entry in managed_entries):
        raise TypeError("Package manifest managed_entries must be a string list")

    output_dir.mkdir(parents=True, exist_ok=True)
    asset_name = f"{APP_NAME}-v{version}-{platform}{suffix}"
    asset_path = output_dir / asset_name
    if suffix == ".zip":
        with zipfile.ZipFile(asset_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for entry in managed_entries:
                source = bundle_dir / entry
                if source.is_dir():
                    for path in sorted(source.rglob("*")):
                        if path.is_file():
                            archive.write(path, Path(APP_NAME) / path.relative_to(bundle_dir))
                elif source.is_file():
                    archive.write(source, Path(APP_NAME) / entry)
                else:
                    raise FileNotFoundError(f"Managed package entry is missing: {source}")
    else:
        if _MANIFEST_NAME not in managed_entries or "_internal" not in managed_entries:
            raise ValueError("Package manifest and _internal must be managed entries")
        with tarfile.open(asset_path, "w:gz") as archive:
            archive.dereference = True
            # Streaming verification needs only these two members, before any application payload.
            archive.add(package_manifest_path, arcname=_MANIFEST_MEMBER, recursive=False)
            archive.add(bundle_dir / _HELPER_PATH, arcname=_HELPER_MEMBER, recursive=False)
            for entry in managed_entries:
                if entry == _MANIFEST_NAME:
                    continue
                source = bundle_dir / entry
                if not source.exists():
                    raise FileNotFoundError(f"Managed package entry is missing: {source}")
                archive.add(source, arcname=Path(APP_NAME) / entry, filter=_exclude_helper)

    return asset_path, _verify_archived_helper(asset_path)
