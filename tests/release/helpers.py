import hashlib
import io
import tarfile
import zipfile
from collections.abc import Mapping
from pathlib import Path

from app.const import APP_NAME
from app.update.container import (
    FileEntry,
    PlatformIndex,
    UpdateDataIndex,
    decode_index,
)
from app.update.model import (
    UPDATE_DATA_NAME,
    PackageManifest,
    ReleaseAssetSpec,
    ReleaseCompatibility,
    UpdateDataSpec,
    UpdateManifest,
)
from scripts.release import declaration as declarations
from scripts.release import package, publish
from scripts.release.update_data import generate_update_data

COMMIT = "a" * 40


def make_release_assets(
    root: Path, commit: str = COMMIT, *, bridges: tuple[ReleaseCompatibility, ...] = ()
) -> list[publish.ReleaseAsset]:
    declaration = declarations.read_declaration()
    version = declaration.version
    archives = {
        platform: root / f"{APP_NAME}-v{version}-{platform}{suffix}"
        for platform, suffix in package.PLATFORM_SUFFIXES.items()
    }
    for platform, path in archives.items():
        files = platform_files(
            platform,
            {"runtime.txt": b"runtime-release"},
            version=version,
            commit=commit,
            protocol=declaration.required_updater_protocol,
        )
        write_test_archive(path, files, modes={APP_NAME: 0o755})
    manifest = UpdateManifest(
        schema_version=1,
        version=version,
        tag=f"v{version}",
        commit=commit,
        min_upgrade_version=declaration.min_upgrade_version,
        updater_protocol=declaration.required_updater_protocol,
        compatible_releases=list(bridges),
        assets={
            platform: ReleaseAssetSpec(name=path.name, size=path.stat().st_size, sha256=package.sha256_file(path))
            for platform, path in archives.items()
        },
    )
    manifest.update_data = generate_update_data(manifest, archives, output_dir=root)
    root.joinpath("update-manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")
    return publish.get_release_assets(root)


def project_source(version: str, minimum: str, protocol: int) -> str:
    return (
        f'[project]\nversion = "{version}"\n'
        f'[tool.wplace.update]\nmin_upgrade_version = "{minimum}"\n'
        f"required_updater_protocol = {protocol}\n"
    )


def noisy_bytes(size: int, seed: int) -> bytes:
    output = bytearray()
    counter = 0
    while len(output) < size:
        output.extend(hashlib.sha256(f"{seed}:{counter}".encode()).digest())
        counter += 1
    return bytes(output[:size])


def platform_files(
    platform: str, internal: Mapping[str, bytes], *, version: str = "0.3.5", commit: str = COMMIT, protocol: int = 1
) -> dict[str, bytes]:
    executable = f"{APP_NAME}.exe" if platform.startswith("windows") else APP_NAME
    manifest = PackageManifest(
        schema_version=1,
        version=version,
        tag=f"v{version}",
        commit=commit,
        updater_protocol=protocol,
        executable=executable,
        managed_entries=[executable, "_internal", "package-manifest.json"],
    )
    return {
        executable: b"exe-content",
        "package-manifest.json": manifest.model_dump_json().encode(),
        **{f"_internal/{path}": data for path, data in internal.items()},
    }


def write_test_archive(
    path: Path,
    files: Mapping[str, bytes],
    *,
    modes: Mapping[str, int] | None = None,
) -> dict[str, FileEntry]:
    entries: dict[str, FileEntry] = {}
    if path.name.endswith(".zip"):
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in sorted(files):
                data = files[name]
                archive.writestr(f"{APP_NAME}/{name}", data)
                entries[name] = FileEntry(path=name, size=len(data), sha256=hashlib.sha256(data).hexdigest())
        return entries
    with tarfile.open(path, "w:gz") as archive:
        for name in sorted(files):
            data = files[name]
            mode = (modes or {}).get(name, 0o644)
            info = tarfile.TarInfo(f"{APP_NAME}/{name}")
            info.size = len(data)
            info.mode = mode
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
            entries[name] = FileEntry(
                path=name,
                size=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                mode=mode & 0o777,
            )
    return entries


def build_release_archives(
    root: Path,
    version: str,
    internal: Mapping[str, bytes],
    *,
    commit: str = COMMIT,
) -> tuple[dict[str, Path], dict[str, dict[str, FileEntry]]]:
    root.mkdir(parents=True, exist_ok=True)
    archives: dict[str, Path] = {}
    entries: dict[str, dict[str, FileEntry]] = {}
    for platform, suffix in package.PLATFORM_SUFFIXES.items():
        path = root / f"{APP_NAME}-v{version}-{platform}{suffix}"
        files = platform_files(platform, internal, version=version, commit=commit)
        entries[platform] = write_test_archive(path, files, modes={APP_NAME: 0o755})
        archives[platform] = path
    return archives, entries


def make_manifest(version: str, commit: str, update_data: UpdateDataSpec | None = None) -> UpdateManifest:
    return UpdateManifest(
        schema_version=1,
        version=version,
        min_upgrade_version="0.2.0",
        compatible_releases=[],
        tag=f"v{version}",
        commit=commit,
        updater_protocol=1,
        assets={
            platform: {
                "name": f"{APP_NAME}-v{version}-{platform}{suffix}",
                "size": 10,
                "sha256": "b" * 64,
            }
            for platform, suffix in package.PLATFORM_SUFFIXES.items()
        },
        update_data=update_data,
    )


def make_baseline_index(
    version: str,
    commit: str,
    platform_entries: Mapping[str, Mapping[str, FileEntry]],
    changed: frozenset[str],
) -> UpdateDataIndex:
    platforms: dict[str, PlatformIndex] = {}
    for platform, entries in platform_entries.items():
        files: list[FileEntry] = []
        for name in sorted(entries):
            entry = entries[name]
            if name in changed:
                old = f"old:{version}:{platform}:{name}".encode()
                entry = entry.model_copy(update={"size": len(old), "sha256": hashlib.sha256(old).hexdigest()})
            files.append(entry)
        platforms[platform] = PlatformIndex(files=files, segments=[], baselines=[])
    return UpdateDataIndex(format=1, version=version, commit=commit, platforms=platforms)


def read_generated(
    output_dir: Path,
    version: str,
    commit: str,
    spec: UpdateDataSpec,
) -> tuple[bytes, UpdateDataIndex]:
    raw = (output_dir / UPDATE_DATA_NAME).read_bytes()
    assert len(raw) == spec.size
    assert hashlib.sha256(raw).hexdigest() == spec.sha256
    header = raw[: spec.index.size]
    assert hashlib.sha256(header).hexdigest() == spec.index.sha256
    return raw, decode_index(header, make_manifest(version, commit, spec))
