"""Generate incremental update-data.bin containers from final release archives."""

import hashlib
import stat
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Protocol
lazy import gzip
lazy import shutil
lazy import tarfile
lazy import tempfile
lazy import zipfile

from app.const import APP_NAME
from app.update.container import (
    MAX_TARGET_SIZE,
    Baseline,
    FileEntry,
    PlatformIndex,
    Segment,
    UpdateDataIndex,
    decode_index,
    encode_index,
)
from app.update.model import (
    UPDATE_DATA_FORMAT,
    UPDATE_DATA_NAME,
    DigestSpec,
    UpdateDataSpec,
    UpdateManifest,
    is_safe_filename_segment,
)

READ_CHUNK_SIZE = 1024 * 1024
PREVIOUS_RELEASE_BUDGET_PERCENT = 60
OLDER_RELEASE_BUDGET_PERCENT = 40


@dataclass(frozen=True)
class UpdateDataBaseline:
    """One verified prior release index available as an incremental baseline."""

    index: UpdateDataIndex
    previous: bool = False


@dataclass(frozen=True)
class _Layer:
    path: Path
    size: int


class _Readable(Protocol):
    def read(self, n: int = -1, /) -> bytes: ...


class _InventoryWriter:
    def __init__(self, destination: Path | None) -> None:
        self.destination = destination
        self.entries: dict[str, FileEntry] = {}
        self.seen_files: set[str] = set()
        self.seen_dirs: set[str] = set()
        self.explicit_dirs: set[str] = set()
        self.total_size = 0

    def add_directory(self, name: str) -> None:
        relative = _relative_member_path(name, directory=True)
        _validate_directory_path(relative)
        if not relative:
            return
        folded = relative.casefold()
        if folded in self.seen_files:
            raise ValueError(f"Archive directory collides with a file: {name!r}")
        parts = relative.split("/")
        for index in range(1, len(parts)):
            if "/".join(parts[:index]).casefold() in self.seen_files:
                raise ValueError(f"Archive directory collides with a file: {name!r}")
        self._remember_directories(relative)
        self.explicit_dirs.add(relative)

    def add_file(self, name: str, stream: _Readable, *, mode: int | None, declared_size: int) -> None:
        relative = FileEntry.validate_path(_relative_member_path(name, directory=False))
        folded = relative.casefold()
        if folded in self.seen_files or folded in self.seen_dirs:
            raise ValueError(f"Duplicate or colliding archive member: {name!r}")
        parts = relative.split("/")
        for index in range(1, len(parts)):
            if "/".join(parts[:index]).casefold() in self.seen_files:
                raise ValueError(f"Archive member collides with a file: {name!r}")
        if declared_size < 0 or declared_size > MAX_TARGET_SIZE:
            raise ValueError(f"Archive member exceeds the size limit: {name!r}")
        if self.total_size + declared_size > MAX_TARGET_SIZE:
            raise ValueError("Archive expands beyond the allowed size")

        target = None if self.destination is None else self.destination.joinpath(*parts)
        if target is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        size = 0
        with target.open("xb") if target is not None else nullcontext() as output:
            while chunk := stream.read(READ_CHUNK_SIZE):
                size += len(chunk)
                if size > declared_size or self.total_size + size > MAX_TARGET_SIZE:
                    raise ValueError(f"Archive member size mismatch: {name!r}")
                digest.update(chunk)
                if output is not None:
                    output.write(chunk)
        if size != declared_size:
            raise ValueError(f"Archive member size mismatch: {name!r}")
        self.total_size += size
        self.entries[relative] = FileEntry(path=relative, size=size, sha256=digest.hexdigest(), mode=mode)
        self.seen_files.add(folded)
        if len(parts) > 1:
            self._remember_directories(relative.rpartition("/")[0])

    def _remember_directories(self, relative: str) -> None:
        parts = relative.split("/")
        for index in range(1, len(parts) + 1):
            self.seen_dirs.add("/".join(parts[:index]).casefold())

    def finish(self) -> PlatformIndex:
        if not self.entries:
            raise ValueError("Archive contains no package files")
        # Archive members can appear in any order and omit intermediate directories.
        leaves = self.explicit_dirs.copy()
        for name in chain(self.entries, self.explicit_dirs):
            while "/" in name:
                name = name.rpartition("/")[0]
                leaves.discard(name)
        return PlatformIndex(
            files=[self.entries[path] for path in sorted(self.entries)],
            empty_dirs=sorted(leaves),
            segments=[],
            baselines=[],
        )


def _relative_member_path(name: str, *, directory: bool) -> str:
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or ":" in name
        or "\x00" in name
        or any(ord(char) < 0x20 for char in name)
    ):
        raise ValueError(f"Unsafe archive member: {name!r}")
    trimmed = name[:-1] if directory and name.endswith("/") else name
    if not trimmed:
        raise ValueError(f"Unsafe archive member: {name!r}")
    parts = trimmed.split("/")
    if not all(is_safe_filename_segment(part) for part in parts):
        raise ValueError(f"Unsafe archive member: {name!r}")
    if parts[0] != APP_NAME:
        raise ValueError(f"Archive member is outside the package root: {name!r}")
    if len(parts) == 1:
        if not directory:
            raise ValueError(f"Archive member is outside the package root: {name!r}")
        return ""
    return "/".join(parts[1:])


def _validate_directory_path(relative: str) -> None:
    if not relative or relative == "_internal" or relative.startswith("_internal/"):
        return
    raise ValueError(f"Unmanaged archive directory: {relative!r}")


def _inventory_zip(archive: Path, destination: Path | None) -> PlatformIndex:
    writer = _InventoryWriter(destination)
    try:
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                file_type = stat.S_IFMT(info.external_attr >> 16)
                if info.is_dir():
                    if file_type not in {0, stat.S_IFDIR}:
                        raise ValueError(f"Archive contains a non-directory entry: {info.filename!r}")
                    writer.add_directory(info.filename)
                    continue
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError(f"Archive contains a symbolic link: {info.filename!r}")
                if file_type not in {0, stat.S_IFREG}:
                    raise ValueError(f"Archive contains a non-regular entry: {info.filename!r}")
                with bundle.open(info) as stream:
                    writer.add_file(info.filename, stream, mode=None, declared_size=info.file_size)
    except (zipfile.BadZipFile, RuntimeError) as exc:
        raise ValueError(f"Invalid ZIP archive: {archive.name}") from exc
    return writer.finish()


def _inventory_tar(archive: Path, destination: Path | None) -> PlatformIndex:
    writer = _InventoryWriter(destination)
    try:
        with tarfile.open(archive, mode="r:gz") as bundle:
            for member in bundle:
                if member.isdir():
                    writer.add_directory(member.name)
                    continue
                if member.issym() or member.islnk():
                    raise ValueError(f"Archive contains a link: {member.name!r}")
                if not member.isfile():
                    raise ValueError(f"Archive contains a non-regular entry: {member.name!r}")
                stream = bundle.extractfile(member)
                if stream is None:
                    raise ValueError(f"Cannot read archive member: {member.name!r}")
                with stream:
                    writer.add_file(member.name, stream, mode=member.mode & 0o777, declared_size=member.size)
    except tarfile.TarError as exc:
        raise ValueError(f"Invalid TAR archive: {archive.name}") from exc
    return writer.finish()


def inventory_archive(archive: Path, destination: Path | None) -> PlatformIndex:
    """Hash the final archive, materializing files only when building payload layers."""
    if archive.name.endswith(".zip"):
        return _inventory_zip(archive, destination)
    if archive.name.endswith(".tar.gz"):
        return _inventory_tar(archive, destination)
    raise ValueError(f"Unsupported release archive: {archive.name}")


def _compress_layer(source: Path, files: Sequence[FileEntry], indices: Sequence[int], destination: Path) -> None:
    with (
        destination.open("wb") as raw,
        gzip.GzipFile(
            filename="",
            mode="wb",
            fileobj=raw,
            compresslevel=6,
            mtime=0,
        ) as compressed,
    ):
        for number in indices:
            path = source.joinpath(*files[number].path.split("/"))
            with path.open("rb") as stream:
                while chunk := stream.read(READ_CHUNK_SIZE):
                    compressed.write(chunk)


def _digest_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(READ_CHUNK_SIZE):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _build_platform_layers(
    *,
    platform: str,
    inventory: PlatformIndex,
    source: Path,
    full_size: int,
    baselines: Sequence[UpdateDataBaseline],
    work_dir: Path,
    layer_prefix: str,
    offset_start: int,
) -> tuple[PlatformIndex, list[_Layer], int]:
    # A baseline needs only the prefix through its last changed file's layer.
    files = inventory.files
    file_layers = [0] * len(files)
    segments: list[Segment] = []
    accepted_baselines: list[Baseline] = []
    layers: list[_Layer] = []
    rejected_layers: dict[tuple[int, ...], int] = {}
    rejected_baselines: dict[str, int] = {}
    payload_offset = offset_start
    platform_bytes = 0
    layer_number = 0
    previous_budget = full_size * PREVIOUS_RELEASE_BUDGET_PERCENT // 100
    older_budget = full_size * OLDER_RELEASE_BUDGET_PERCENT // 100

    for candidate in baselines:
        old_platform = candidate.index.platforms.get(platform)
        if old_platform is None:
            continue
        old_files = {entry.path: entry for entry in old_platform.files}
        required_prefix = 0
        uncovered: list[int] = []
        for number, entry in enumerate(files):
            if old_files.get(entry.path) == entry:
                continue
            if layer := file_layers[number]:
                required_prefix = max(required_prefix, layer)
            else:
                uncovered.append(number)
        indices = tuple(uncovered)
        version = candidate.index.version
        commit = candidate.index.commit
        if not indices:
            accepted_baselines.append(Baseline(version=version, commit=commit, segment_count=required_prefix))
            continue

        budget = previous_budget if candidate.previous else older_budget
        if not candidate.previous and platform_bytes >= budget:
            rejected_baselines[version] = platform_bytes
            continue
        if indices in rejected_layers and platform_bytes + rejected_layers[indices] > budget:
            rejected_baselines[version] = platform_bytes + rejected_layers[indices]
            continue

        layer_path = work_dir / f"{layer_prefix}-{layer_number}.gz"
        layer_number += 1
        _compress_layer(source, files, indices, layer_path)
        layer_size, layer_sha256 = _digest_file(layer_path)
        cost = platform_bytes + layer_size
        if cost > budget:
            rejected_layers[indices] = layer_size
            rejected_baselines[version] = cost
            layer_path.unlink()
            continue

        segments.append(Segment(offset=payload_offset, size=layer_size, sha256=layer_sha256, files=list(indices)))
        layers.append(_Layer(path=layer_path, size=layer_size))
        payload_offset += layer_size
        platform_bytes += layer_size
        for number in indices:
            file_layers[number] = len(segments)
        accepted_baselines.append(Baseline(version=version, commit=commit, segment_count=len(segments)))

    if rejected_baselines:
        rejected = ", ".join(f"{version}={cost}" for version, cost in rejected_baselines.items())
        print(f"Skipped update data baselines for {platform}: {rejected}", flush=True)
    index = PlatformIndex(files=files, empty_dirs=inventory.empty_dirs, segments=segments, baselines=accepted_baselines)
    return index, layers, payload_offset


def load_baseline_release(folder: Path, *, previous: bool = False) -> UpdateDataBaseline:
    """Load a local release folder as a verified baseline for offline fixtures."""
    manifest = UpdateManifest.model_validate_json((folder / "update-manifest.json").read_text("utf-8"))
    spec = manifest.update_data
    if spec is None or not spec.supported:
        raise ValueError(f"Release folder has no supported update data: {folder}")
    with (folder / UPDATE_DATA_NAME).open("rb") as stream:
        data = stream.read(spec.index.size)
    if len(data) != spec.index.size:
        raise ValueError(f"Update data is truncated: {folder}")
    return UpdateDataBaseline(index=decode_index(data, manifest), previous=previous)


def generate_update_data(
    version: str,
    commit: str,
    archives: Mapping[str, Path],
    baselines: Sequence[UpdateDataBaseline] = (),
    *,
    output_dir: Path,
) -> UpdateDataSpec:
    """Inventory final archives and write ``update-data.bin`` into ``output_dir``.

    Offline entry point for fixtures and publishing: archives are keyed by platform key in
    offset order, and baselines are ordered newest first.
    """
    if not archives:
        raise ValueError("At least one release archive is required")
    for archive in archives.values():
        if not archive.is_file():
            raise FileNotFoundError(f"Release archive is missing: {archive}")
    output_dir.mkdir(parents=True, exist_ok=True)

    layers: list[_Layer] = []
    platforms: dict[str, PlatformIndex] = {}
    payload_offset = 0
    with tempfile.TemporaryDirectory(prefix="update-data-") as temporary:
        work_dir = Path(temporary)
        for number, (platform, archive) in enumerate(archives.items()):
            source = work_dir / f"source-{number}"
            if not any(platform in baseline.index.platforms for baseline in baselines):
                platforms[platform] = inventory_archive(archive, None)
                continue
            platform_index, accepted, payload_offset = _build_platform_layers(
                platform=platform,
                inventory=inventory_archive(archive, source),
                source=source,
                full_size=archive.stat().st_size,
                baselines=baselines,
                work_dir=work_dir,
                layer_prefix=f"layer-{number}",
                offset_start=payload_offset,
            )
            platforms[platform] = platform_index
            layers.extend(accepted)
            shutil.rmtree(source)

        index = UpdateDataIndex(format=UPDATE_DATA_FORMAT, version=version, commit=commit, platforms=platforms)
        header = encode_index(index)
        total_size = len(header) + sum(layer.size for layer in layers)
        temporary_output = output_dir / f".{UPDATE_DATA_NAME}.tmp"
        digest = hashlib.sha256()
        written = 0
        try:
            with temporary_output.open("wb") as output:
                output.write(header)
                digest.update(header)
                written += len(header)
                for layer in layers:
                    with layer.path.open("rb") as stream:
                        while chunk := stream.read(READ_CHUNK_SIZE):
                            output.write(chunk)
                            digest.update(chunk)
                            written += len(chunk)
            if written != total_size or temporary_output.stat().st_size != total_size:
                raise RuntimeError("Generated update data size mismatch")
            temporary_output.replace(output_dir / UPDATE_DATA_NAME)
        except BaseException:
            temporary_output.unlink(missing_ok=True)
            raise

    return UpdateDataSpec(
        name=UPDATE_DATA_NAME,
        format=UPDATE_DATA_FORMAT,
        size=total_size,
        sha256=digest.hexdigest(),
        index=DigestSpec(size=len(header), sha256=hashlib.sha256(header).hexdigest()),
    )
