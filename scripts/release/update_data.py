"""Generate incremental update-data.bin containers from final release archives."""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
lazy import gzip
lazy import shutil
lazy import tempfile

from app.update.container import (
    Baseline,
    FileEntry,
    PlatformIndex,
    Segment,
    UpdateDataIndex,
    decode_index,
    encode_index,
)
from app.update.errors import IncrementalError
from app.update.incremental import validate_managed_entries
from app.update.model import (
    UPDATE_DATA_FORMAT,
    UPDATE_DATA_NAME,
    DigestSpec,
    UpdateDataSpec,
    UpdateManifest,
    expected_executable_name,
)

from .inventory import READ_CHUNK_SIZE, inventory_archive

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


def _inventory_target(
    manifest: UpdateManifest, platform: str, archive: Path, destination: Path | None
) -> PlatformIndex:
    inventory, package = inventory_archive(archive, destination)
    executable = expected_executable_name(platform)
    if not package.matches_release(manifest, executable):
        raise ValueError(f"Package identity does not match release for {platform}")
    if set(package.managed_entries) != {executable, "_internal", "package-manifest.json"}:
        raise ValueError(f"Unexpected managed entries for {platform}")
    try:
        validate_managed_entries(inventory, package)
    except IncrementalError as exc:
        raise ValueError(f"Archive contents do not match managed entries for {platform}") from exc
    if platform.startswith("linux-"):
        mode = next(entry.mode for entry in inventory.files if entry.path == executable)
        if mode is None or not mode & 0o100:
            raise ValueError(f"Package executable is not executable for {platform}")
    return inventory


def generate_update_data(
    manifest: UpdateManifest,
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
            has_baseline = any(platform in baseline.index.platforms for baseline in baselines)
            inventory = _inventory_target(manifest, platform, archive, source if has_baseline else None)
            if not has_baseline:
                platforms[platform] = inventory
                continue
            platform_index, accepted, payload_offset = _build_platform_layers(
                platform=platform,
                inventory=inventory,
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

        index = UpdateDataIndex(
            format=UPDATE_DATA_FORMAT, version=manifest.version, commit=manifest.commit, platforms=platforms
        )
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
