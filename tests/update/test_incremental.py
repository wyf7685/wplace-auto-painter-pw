import gzip
import hashlib
import io
import os
import shutil
import stat
import tarfile
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

import app.update.archive as archive_module
import app.update.incremental as incremental
import app.update.service as service
from app.const import APP_NAME
from app.log import logger
from app.update import DownloadPhase, UpdateCancelled, cancellation_scope
from app.update.container import Baseline, FileEntry, PlatformIndex, Segment, UpdateDataIndex, encode_index
from app.update.errors import IncrementalErrorCode, UpdateError, UpdateErrorCode
from app.update.model import (
    DigestSpec,
    PackageManifest,
    ReleaseAssetSpec,
    UpdateDataSpec,
    UpdateInfo,
    UpdateManifest,
    current_platform_key,
    expected_executable_name,
)
from app.update.service import UpdateService
from app.version import BuildInfo
from tests.release.helpers import write_test_archive

PLATFORM = current_platform_key()
EXECUTABLE = expected_executable_name()
LOCAL_VERSION = "0.3.0"
TARGET_VERSION = "0.3.5"
LOCAL_COMMIT = "1" * 40
TARGET_COMMIT = "2" * 40
BAD_COMMIT = "3" * 40
UPDATER_PROTOCOL = 2
DEFAULT_GROUPS = (
    [EXECUTABLE, "_internal/app.py", "_internal/new.txt", "_internal/empty.txt"],
    ["package-manifest.json"],
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _package_manifest(
    version: str = TARGET_VERSION,
    commit: str = TARGET_COMMIT,
    protocol: int = UPDATER_PROTOCOL,
) -> PackageManifest:
    return PackageManifest(
        schema_version=1,
        version=version,
        tag=f"v{version}",
        commit=commit,
        updater_protocol=protocol,
        executable=EXECUTABLE,
        managed_entries=[EXECUTABLE, "_internal", "package-manifest.json"],
    )


def _default_target_files() -> dict[str, bytes]:
    return {
        EXECUTABLE: b"target-exe",
        "_internal/app.py": b"target-app-" * 50,
        "_internal/new.txt": b"new-file-content",
        "_internal/empty.txt": b"",
        "_internal/keep.txt": b"keep-content",
        "_internal/local-empty.txt": b"",
        "package-manifest.json": _package_manifest().model_dump_json().encode(),
    }


DEFAULT_LOCAL_FILES = {
    EXECUTABLE: b"old-exe",
    "_internal/app.py": b"old-app",
    "_internal/keep.txt": b"keep-content",
    "_internal/local-empty.txt": b"",
    "_internal/old-only.txt": b"old-only",
}


@dataclass(frozen=True)
class Scenario:
    info: UpdateInfo
    update_data: bytes
    index_size: int
    payload_offset: int
    payload_size: int
    target_files: dict[str, bytes]
    local_dir: Path
    updates_dir: Path
    target_size: int
    full_archive: bytes
    index: UpdateDataIndex
    platform: str


def _zip_files(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in sorted(files.items()):
            archive.writestr(f"{APP_NAME}/{path}", data)
    return buffer.getvalue()


def _write_tree(root: Path, files: dict[str, bytes], modes: dict[str, int] | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for path, data in files.items():
        target = root.joinpath(*path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        mode = (modes or {}).get(path)
        if mode and os.name != "nt":
            target.chmod(mode)


def _tree_files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _update_roots(scenario: Scenario) -> list[Path]:
    if not scenario.updates_dir.exists():
        return []
    return list(scenario.updates_dir.iterdir())


def _progress(events: list[tuple[DownloadPhase, int, int]]) -> Callable[[DownloadPhase, int, int], None]:
    return lambda phase, downloaded, total: events.append((phase, downloaded, total))


def _build_index(
    target_files: dict[str, bytes],
    segment_groups: list[list[str]],
    *,
    platform: str = PLATFORM,
    modes: dict[str, int] | None = None,
    entry_overrides: dict[str, dict[str, object]] | None = None,
    compress_segment: Callable[[bytes], bytes] | None = None,
    segment_hashes: list[str] | None = None,
    baseline_version: str = LOCAL_VERSION,
    baseline_commit: str = LOCAL_COMMIT,
    baseline_segment_count: int | None = None,
    version: str = TARGET_VERSION,
    commit: str = TARGET_COMMIT,
) -> tuple[UpdateDataIndex, bytes]:
    paths = sorted(target_files)
    entries: list[FileEntry] = []
    for path in paths:
        data = target_files[path]
        values: dict[str, object] = {
            "path": path,
            "size": len(data),
            "sha256": _sha256(data),
            "mode": (modes or {}).get(path, 0o755 if path == APP_NAME else None),
        }
        if entry_overrides and path in entry_overrides:
            values.update(entry_overrides[path])
        entries.append(FileEntry(**values))
    file_ids = {path: index for index, path in enumerate(paths)}
    payload = bytearray()
    segments: list[Segment] = []
    for group_number, group in enumerate(segment_groups):
        raw = b"".join(target_files[path] for path in group)
        compressed = gzip.compress(raw, mtime=0)
        if compress_segment is not None:
            compressed = compress_segment(raw)
        digest = _sha256(compressed) if segment_hashes is None else segment_hashes[group_number]
        segments.append(
            Segment(
                offset=len(payload),
                size=len(compressed),
                sha256=digest,
                files=[file_ids[path] for path in group],
            )
        )
        payload.extend(compressed)
    baseline = Baseline(
        version=baseline_version,
        commit=baseline_commit,
        segment_count=len(segments) if baseline_segment_count is None else baseline_segment_count,
    )
    index = UpdateDataIndex(
        format=1,
        version=version,
        commit=commit,
        platforms={
            platform: PlatformIndex(
                files=entries, empty_dirs=["_internal/cache/empty"], segments=segments, baselines=[baseline]
            )
        },
    )
    return index, bytes(payload)


def _configure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    target_files: dict[str, bytes] | None = None,
    segment_groups: list[list[str]] | None = None,
    local_files: dict[str, bytes] | None = None,
    archive_files: dict[str, bytes] | None = None,
    modes: dict[str, int] | None = None,
    local_modes: dict[str, int] | None = None,
    index: UpdateDataIndex | None = None,
    payload: bytes | None = None,
    data_format: int = 1,
    local_version: str = LOCAL_VERSION,
    local_commit: str | None = LOCAL_COMMIT,
    target_version: str = TARGET_VERSION,
    target_commit: str = TARGET_COMMIT,
) -> Scenario:
    target_files = _default_target_files() if target_files is None else target_files
    segment_groups = [list(group) for group in DEFAULT_GROUPS] if segment_groups is None else segment_groups
    local_files = DEFAULT_LOCAL_FILES if local_files is None else local_files
    if index is None:
        index, payload = _build_index(
            target_files,
            segment_groups,
            modes=modes,
            version=target_version,
            commit=target_commit,
        )
    else:
        payload = b"" if payload is None else payload
    platform = next(iter(index.platforms))
    full_files = target_files if archive_files is None else archive_files
    full_archive = _zip_files(full_files)
    asset = ReleaseAssetSpec(name="pkg.zip", size=len(full_archive), sha256=_sha256(full_archive))
    header = encode_index(index)
    update_data = header + payload
    data_spec = UpdateDataSpec(
        name="update-data.bin",
        format=data_format,
        size=len(update_data),
        sha256=_sha256(update_data),
        index=DigestSpec(size=len(header), sha256=_sha256(header)),
    )
    manifest = UpdateManifest(
        schema_version=1,
        version=target_version,
        tag=f"v{target_version}",
        min_upgrade_version="0.2.0",
        compatible_releases=[],
        commit=target_commit,
        updater_protocol=UPDATER_PROTOCOL,
        assets={platform: asset},
        update_data=data_spec,
    )
    info = UpdateInfo(
        manifest=manifest,
        asset=asset,
        asset_url="https://github.com/pkg.zip",
        release_url="https://github.com/release",
        release_notes="",
        latest_version=target_version,
        update_data_url="https://github.com/update-data.bin",
    )
    local_dir = tmp_path / "install"
    _write_tree(local_dir, local_files, local_modes)
    updates_dir = tmp_path / "updates"
    local_build = BuildInfo(
        local_version,
        f"v{local_version}",
        local_commit,
        UPDATER_PROTOCOL,
    )
    monkeypatch.setattr(service, "IS_FROZEN", True)
    monkeypatch.setattr(service, "UPDATES_DIR", updates_dir)
    monkeypatch.setattr(service, "INSTALL_DIR", local_dir)
    monkeypatch.setattr(service.assets, "update_helper", Path(__file__))
    monkeypatch.setattr(service, "get_build_info", lambda: local_build)
    platform_index = index.platforms[platform]
    selected = platform_index.segments[: platform_index.baselines[0].segment_count]
    return Scenario(
        info=info,
        update_data=update_data,
        index_size=len(header),
        payload_offset=selected[0].offset if selected else 0,
        payload_size=sum(segment.size for segment in selected),
        target_files=target_files,
        local_dir=local_dir,
        updates_dir=updates_dir,
        target_size=sum(entry.size for entry in platform_index.files),
        full_archive=full_archive,
        index=index,
        platform=platform,
    )


class FakeRange:
    def __init__(
        self,
        scenario: Scenario,
        *,
        chunk_size: int = 7,
        transform: Callable[[int, int, bytes], bytes] | None = None,
        error: Callable[[str, int, int, int], BaseException | None] | None = None,
    ) -> None:
        self.url = "https://github.com/update-data.bin"
        self.data = scenario.update_data
        self.chunk_size = chunk_size
        self.transform = transform
        self.error = error
        self.calls: list[tuple[str, int, int, int]] = []
        self.closed = 0

    def __call__(self, url: str, offset: int, length: int, total: int) -> Iterator[memoryview]:
        self.calls.append((url, offset, length, total))
        if self.error is not None:
            failure = self.error(url, offset, length, total)
            if failure is not None:
                raise failure
        data = self.data[offset : offset + length]
        if self.transform is not None:
            data = self.transform(offset, length, data)
        chunk_size = self.chunk_size

        def generate() -> Iterator[memoryview]:
            try:
                for start in range(0, len(data), chunk_size):
                    yield memoryview(data[start : start + chunk_size])
            finally:
                self.closed += 1

        return generate()


class LazyChunks:
    def __init__(
        self,
        data: bytes,
        *,
        chunk_size: int = 11,
        error: BaseException | None = None,
        error_after: int | None = None,
    ) -> None:
        self.data = data
        self.chunk_size = chunk_size
        self.error = error
        self.error_after = error_after
        self.iterated = False
        self.calls = 0

    def __iter__(self) -> Iterator[memoryview]:
        self.iterated = True
        self.calls += 1
        for yielded, start in enumerate(range(0, len(self.data), self.chunk_size)):
            if self.error is not None and (self.error_after is None or yielded >= self.error_after):
                raise self.error
            yield memoryview(self.data[start : start + self.chunk_size])


def test_prepare_incremental_stages_target_and_discards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    range_server = FakeRange(scenario, chunk_size=7)
    chunks = LazyChunks(scenario.full_archive)
    events: list[tuple[DownloadPhase, int, int]] = []

    prepared = UpdateService().prepare(
        scenario.info,
        chunks,
        _progress(events),
        fetch_range=range_server,
    )

    assert not chunks.iterated
    empty = prepared.payload_dir / "_internal/cache/empty"
    assert empty.is_dir()
    assert not any(empty.iterdir())
    data_size = len(scenario.update_data)
    assert range_server.calls == [
        ("https://github.com/update-data.bin", 0, scenario.index_size, data_size),
        (
            "https://github.com/update-data.bin",
            scenario.index_size + scenario.payload_offset,
            scenario.payload_size,
            data_size,
        ),
    ]
    assert range_server.closed == 2
    assert events[0] == (DownloadPhase.INDEX, 0, scenario.index_size)
    assert events[-1] == (DownloadPhase.PAYLOAD, scenario.payload_size, scenario.payload_size)
    assert events.index((DownloadPhase.INDEX, scenario.index_size, scenario.index_size)) < events.index(
        (DownloadPhase.PAYLOAD, 0, scenario.payload_size)
    )
    assert _tree_files(prepared.payload_dir) == scenario.target_files
    assert prepared.package_manifest.version == TARGET_VERSION
    assert prepared.package_manifest.commit == TARGET_COMMIT
    assert prepared.archive_path is None
    update_root = prepared.payload_dir.parent.parent
    assert update_root.parent == scenario.updates_dir
    assert prepared.payload_dir == update_root / "staging" / APP_NAME
    assert list(scenario.updates_dir.iterdir()) == [update_root]

    UpdateService.discard(prepared)
    assert not update_root.exists()


def test_prepare_incremental_local_only_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target_files = _default_target_files()
    local_files = {**target_files, "_internal/old-only.txt": b"old"}
    scenario = _configure(
        tmp_path,
        monkeypatch,
        target_files=target_files,
        local_files=local_files,
        segment_groups=[],
    )
    range_server = FakeRange(scenario)
    events: list[tuple[DownloadPhase, int, int]] = []
    chunks = LazyChunks(scenario.full_archive)

    prepared = UpdateService().prepare(
        scenario.info,
        chunks,
        _progress(events),
        fetch_range=range_server,
    )

    assert not chunks.iterated
    assert scenario.payload_size == 0
    assert len(range_server.calls) == 1
    assert events[0] == (DownloadPhase.INDEX, 0, scenario.index_size)
    assert events[-1] == (DownloadPhase.INDEX, scenario.index_size, scenario.index_size)
    assert all(phase is DownloadPhase.INDEX for phase, _, _ in events)
    assert _tree_files(prepared.payload_dir) == target_files


def test_prepare_incremental_uses_baseline_segment_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target_files = _default_target_files()
    local_files = {**DEFAULT_LOCAL_FILES, "package-manifest.json": target_files["package-manifest.json"]}
    index, payload = _build_index(target_files, [list(group) for group in DEFAULT_GROUPS], baseline_segment_count=1)
    scenario = _configure(
        tmp_path,
        monkeypatch,
        target_files=target_files,
        segment_groups=[list(group) for group in DEFAULT_GROUPS],
        local_files=local_files,
        index=index,
        payload=payload,
    )
    range_server = FakeRange(scenario, chunk_size=5)
    chunks = LazyChunks(scenario.full_archive)
    events: list[tuple[DownloadPhase, int, int]] = []

    prepared = UpdateService().prepare(
        scenario.info,
        chunks,
        _progress(events),
        fetch_range=range_server,
    )

    assert not chunks.iterated
    assert scenario.payload_offset == 0
    assert scenario.payload_size == len(payload) - scenario.index.platforms[scenario.platform].segments[1].size
    assert len(range_server.calls) == 2
    assert range_server.calls[1][1] == scenario.index_size
    assert range_server.calls[1][2] == scenario.payload_size
    assert events[-1] == (DownloadPhase.PAYLOAD, scenario.payload_size, scenario.payload_size)
    assert _tree_files(prepared.payload_dir) == target_files


def test_prepare_incremental_preserves_target_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target_files = _default_target_files()
    scenario = _configure(
        tmp_path,
        monkeypatch,
        target_files=target_files,
        modes={
            "_internal/keep.txt": 0o755,
            "_internal/app.py": 0o640,
            "_internal/empty.txt": 0,
            "_internal/local-empty.txt": 0,
        },
        local_modes={"_internal/keep.txt": 0o600},
    )
    range_server = FakeRange(scenario, chunk_size=8)
    chunks = LazyChunks(scenario.full_archive)

    prepared = UpdateService().prepare(scenario.info, chunks, lambda *_: None, fetch_range=range_server)

    assert not chunks.iterated
    if os.name != "nt":
        assert stat.S_IMODE((prepared.payload_dir / EXECUTABLE).stat().st_mode) == 0o755
        assert stat.S_IMODE((prepared.payload_dir / "_internal/keep.txt").stat().st_mode) == 0o755
        assert stat.S_IMODE((prepared.payload_dir / "_internal/app.py").stat().st_mode) == 0o640
        for name in ("empty.txt", "local-empty.txt"):
            path = prepared.payload_dir / "_internal" / name
            assert stat.S_IMODE(path.stat().st_mode) == 0
            path.chmod(0o400)
    assert _tree_files(prepared.payload_dir) == target_files


@pytest.mark.parametrize("mode", [None, 0, 0o644, 0o655, 0o700, 0o755])
@pytest.mark.parametrize("reuse", [False, True])
def test_linux_incremental_requires_owner_execute_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int | None, *, reuse: bool
) -> None:
    platform = "linux-x86_64"
    monkeypatch.setattr(service, "current_platform_key", lambda: platform)
    monkeypatch.setattr(service, "expected_executable_name", lambda: APP_NAME)
    package = _package_manifest().model_copy(
        update={"executable": APP_NAME, "managed_entries": [APP_NAME, "_internal", "package-manifest.json"]}
    )
    files = {
        APP_NAME: b"target",
        "_internal/runtime": b"runtime",
        "package-manifest.json": package.model_dump_json().encode(),
    }
    local = {APP_NAME: files[APP_NAME]} if reuse else {}
    index, payload = _build_index(
        files,
        [[name for name in files if name not in local]],
        platform=platform,
        entry_overrides={APP_NAME: {"mode": mode}},
    )
    scenario = _configure(
        tmp_path,
        monkeypatch,
        target_files=files,
        local_files=local,
        local_modes={APP_NAME: 0o755},
        index=index,
        payload=payload,
    )
    archive = tmp_path / "pkg.tar.gz"
    write_test_archive(archive, files, modes={APP_NAME: 0o755})
    data = archive.read_bytes()
    asset = ReleaseAssetSpec(name=archive.name, size=len(data), sha256=_sha256(data))
    scenario.info.manifest.assets[platform] = asset
    info = replace(scenario.info, asset=asset, asset_url=f"https://github.com/{archive.name}")
    full = LazyChunks(data)
    ranges = FakeRange(scenario)
    prepared = UpdateService().prepare(info, full, lambda *_: None, fetch_range=ranges)

    if mode in (0o700, 0o755):
        assert full.calls == 0
        assert prepared.archive_path is None
    else:
        assert full.calls == 1
        assert prepared.archive_path is not None
        assert len(ranges.calls) == 1
    assert _tree_files(prepared.payload_dir) == files
    assert _update_roots(scenario) == [prepared.payload_dir.parent.parent]
    if os.name != "nt":
        assert (prepared.payload_dir / APP_NAME).stat().st_mode & stat.S_IXUSR


@pytest.mark.parametrize(
    "case",
    ["unsupported-format", "bad-index-hash", "index-release-mismatch", "index-range-error"],
)
def test_prepare_incremental_falls_back_for_unsupported_or_bad_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    scenario = _configure(tmp_path, monkeypatch, data_format=2) if case == "unsupported-format" else None
    if scenario is None and case == "index-release-mismatch":
        index, payload = _build_index(
            _default_target_files(),
            [list(group) for group in DEFAULT_GROUPS],
            commit=BAD_COMMIT,
        )
        scenario = _configure(tmp_path, monkeypatch, index=index, payload=payload)
    if scenario is None:
        scenario = _configure(tmp_path, monkeypatch)
    if case == "unsupported-format":
        range_server = FakeRange(scenario)
    elif case == "bad-index-hash":
        range_server = FakeRange(
            scenario,
            transform=lambda offset, _length, data: bytes([data[0] ^ 1]) + data[1:] if offset == 0 else data,
        )
    elif case == "index-release-mismatch":
        range_server = FakeRange(scenario)
    else:
        range_server = FakeRange(
            scenario,
            error=lambda _url, offset, _length, _total: UpdateErrorCode.NETWORK_FAILED.error() if offset == 0 else None,
        )
    chunks = LazyChunks(scenario.full_archive)
    events: list[tuple[DownloadPhase, int, int]] = []

    prepared = UpdateService().prepare(scenario.info, chunks, _progress(events), fetch_range=range_server)

    assert chunks.iterated
    assert chunks.calls == 1
    assert _tree_files(prepared.payload_dir) == scenario.target_files
    if case == "unsupported-format":
        assert range_server.calls == []
    else:
        assert len(range_server.calls) == 1
        assert range_server.calls[0][1] == 0
    asset_size = scenario.info.asset.size
    assert events[-1] == (DownloadPhase.FULL, asset_size, asset_size)
    assert (DownloadPhase.FULL, 0, asset_size) in events


@pytest.mark.parametrize(
    "case",
    ["payload-error", "payload-short", "payload-extra", "segment-bitflip"],
)
def test_prepare_incremental_falls_back_for_range_and_payload_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    if case == "payload-error":
        range_server = FakeRange(
            scenario,
            error=lambda _url, offset, _length, _total: OSError("network down") if offset else None,
        )
    elif case == "payload-short":
        range_server = FakeRange(
            scenario,
            transform=lambda offset, _length, data: data[:-1] if offset else data,
        )
    elif case == "payload-extra":
        range_server = FakeRange(
            scenario,
            transform=lambda offset, _length, data: data + b"x" if offset else data,
        )
    else:
        range_server = FakeRange(
            scenario,
            transform=lambda offset, _length, data: data[:-1] + bytes([data[-1] ^ 1]) if offset else data,
        )
    chunks = LazyChunks(scenario.full_archive)
    events: list[tuple[DownloadPhase, int, int]] = []

    prepared = UpdateService().prepare(scenario.info, chunks, _progress(events), fetch_range=range_server)

    assert chunks.iterated
    assert chunks.calls == 1
    assert _tree_files(prepared.payload_dir) == scenario.target_files
    assert len(range_server.calls) == 2
    assert events[-1] == (DownloadPhase.FULL, scenario.info.asset.size, scenario.info.asset.size)


@pytest.mark.parametrize("case", ["version-mismatch", "commit-mismatch"])
def test_prepare_incremental_falls_back_without_matching_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "version-mismatch":
        scenario = _configure(tmp_path, monkeypatch, local_version="0.2.9")
    else:
        scenario = _configure(tmp_path, monkeypatch, local_commit="9" * 40)
    range_server = FakeRange(scenario)
    chunks = LazyChunks(scenario.full_archive)
    events: list[tuple[DownloadPhase, int, int]] = []

    prepared = UpdateService().prepare(scenario.info, chunks, _progress(events), fetch_range=range_server)

    assert chunks.iterated
    assert chunks.calls == 1
    assert len(range_server.calls) == 1
    assert _tree_files(prepared.payload_dir) == scenario.target_files


@pytest.mark.parametrize("case", ["modified", "missing", "symlink"])
def test_prepare_incremental_falls_back_for_local_source_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    local_files = dict(DEFAULT_LOCAL_FILES)
    if case == "modified":
        local_files["_internal/keep.txt"] = b"tampered"
    elif case == "missing":
        del local_files["_internal/keep.txt"]
    scenario = _configure(tmp_path, monkeypatch, local_files=local_files)
    if case == "symlink":
        target = scenario.local_dir / "_internal/keep.txt"
        external = tmp_path / "external-keep.txt"
        external.write_bytes(b"keep-content")
        target.unlink()
        try:
            target.symlink_to(external)
        except OSError as exc:
            pytest.skip(f"symlink creation is unavailable: {exc}")
    range_server = FakeRange(scenario)
    chunks = LazyChunks(scenario.full_archive)
    events: list[tuple[DownloadPhase, int, int]] = []

    prepared = UpdateService().prepare(scenario.info, chunks, _progress(events), fetch_range=range_server)

    assert chunks.iterated
    assert chunks.calls == 1
    assert len(range_server.calls) == 1
    assert _tree_files(prepared.payload_dir) == scenario.target_files


def test_prepare_incremental_falls_back_for_linked_source_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_files = _default_target_files()
    scenario = _configure(tmp_path, monkeypatch, target_files=target_files, local_files={})
    external = tmp_path / "external-internal"
    external.mkdir()
    for name in ("keep.txt", "local-empty.txt"):
        (external / name).write_bytes(target_files[f"_internal/{name}"])
    local_internal = scenario.local_dir / "_internal"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(external), str(local_internal))
    else:
        local_internal.symlink_to(external, target_is_directory=True)
    range_server = FakeRange(scenario)
    chunks = LazyChunks(scenario.full_archive)
    events: list[tuple[DownloadPhase, int, int]] = []

    prepared = UpdateService().prepare(scenario.info, chunks, _progress(events), fetch_range=range_server)

    assert chunks.iterated
    assert chunks.calls == 1
    assert len(range_server.calls) == 1
    assert _tree_files(prepared.payload_dir) == target_files


def test_prepare_incremental_rejects_linked_source_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target_files = _default_target_files()
    local_files = {**DEFAULT_LOCAL_FILES}
    scenario = _configure(tmp_path, monkeypatch, target_files=target_files, local_files={})
    external = tmp_path / "external-install"
    _write_tree(external, local_files)
    if os.name == "nt":
        import _winapi

        scenario.local_dir.rmdir()
        _winapi.CreateJunction(str(external), str(scenario.local_dir))
    else:
        shutil.rmtree(scenario.local_dir)
        scenario.local_dir.symlink_to(external, target_is_directory=True)
    range_server = FakeRange(scenario)
    chunks = LazyChunks(scenario.full_archive)
    events: list[tuple[DownloadPhase, int, int]] = []

    prepared = UpdateService().prepare(scenario.info, chunks, _progress(events), fetch_range=range_server)

    assert chunks.iterated
    assert chunks.calls == 1
    assert len(range_server.calls) == 1
    assert _tree_files(prepared.payload_dir) == target_files


@pytest.mark.parametrize(
    "case",
    [
        "overflow",
        "truncated",
        "trailing",
        "second-member",
        "segment-sha",
        "file-sha",
        "zero-size-sha",
        "package-mismatch",
        "missing-package-manifest",
    ],
)
def test_prepare_incremental_rejects_bad_segment_or_staging_and_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    target_files = _default_target_files()
    segment_groups = [list(group) for group in DEFAULT_GROUPS]
    index: UpdateDataIndex | None = None
    payload: bytes | None = None
    archive_files: dict[str, bytes] | None = None
    if case == "overflow":
        index, payload = _build_index(
            target_files,
            segment_groups,
            entry_overrides={"_internal/app.py": {"size": 1, "sha256": _sha256(b"t")}},
        )
    elif case == "truncated":
        index, payload = _build_index(
            target_files,
            segment_groups,
            compress_segment=lambda raw: gzip.compress(raw, mtime=0)[:-2],
        )
    elif case == "trailing":
        index, payload = _build_index(
            target_files,
            segment_groups,
            compress_segment=lambda raw: gzip.compress(raw, mtime=0) + b"trailing",
        )
    elif case == "second-member":
        index, payload = _build_index(
            target_files,
            segment_groups,
            compress_segment=lambda raw: gzip.compress(raw, mtime=0) + gzip.compress(b"", mtime=0),
        )
    elif case == "segment-sha":
        index, payload = _build_index(
            target_files,
            segment_groups,
            segment_hashes=["0" * 64, "0" * 64],
        )
    elif case == "file-sha":
        index, payload = _build_index(
            target_files,
            segment_groups,
            entry_overrides={"_internal/app.py": {"sha256": "0" * 64}},
        )
    elif case == "zero-size-sha":
        index, payload = _build_index(
            target_files,
            segment_groups,
            entry_overrides={"_internal/empty.txt": {"sha256": "0" * 64}},
        )
    elif case == "package-mismatch":
        bad_files = dict(target_files)
        bad_files["package-manifest.json"] = _package_manifest(commit=BAD_COMMIT).model_dump_json().encode()
        index, payload = _build_index(bad_files, segment_groups)
        archive_files = target_files
    else:
        missing_manifest = {path: data for path, data in target_files.items() if path != "package-manifest.json"}
        index, payload = _build_index(missing_manifest, segment_groups[:1])
        archive_files = target_files
    scenario = _configure(
        tmp_path,
        monkeypatch,
        target_files=target_files,
        segment_groups=segment_groups,
        index=index,
        payload=payload,
        archive_files=archive_files,
    )
    range_server = FakeRange(scenario)
    chunks = LazyChunks(scenario.full_archive)
    events: list[tuple[DownloadPhase, int, int]] = []

    prepared = UpdateService().prepare(scenario.info, chunks, _progress(events), fetch_range=range_server)

    assert chunks.iterated
    assert chunks.calls == 1
    assert _tree_files(prepared.payload_dir) == target_files
    assert events[-1] == (DownloadPhase.FULL, scenario.info.asset.size, scenario.info.asset.size)


def test_missing_helper_stops_before_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(service.assets, "update_helper", tmp_path / "missing")
    ranges = FakeRange(scenario)
    chunks = LazyChunks(scenario.full_archive)
    with pytest.raises(UpdateError) as error:
        UpdateService().prepare(scenario.info, chunks, lambda *_: None, fetch_range=ranges)
    assert error.value.code is UpdateErrorCode.HELPER_MISSING
    assert not ranges.calls
    assert not chunks.iterated
    assert _update_roots(scenario) == []


def test_prepare_incremental_does_not_fallback_on_disk_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    range_server = FakeRange(scenario)
    chunks = LazyChunks(scenario.full_archive)
    helper = tmp_path / "helper"
    helper.write_bytes(b"x" * (2 * 1024 * 1024))
    monkeypatch.setattr(service.assets, "update_helper", helper)
    available = scenario.target_size + helper.stat().st_size - 1
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: type("Usage", (), {"free": available})())

    with pytest.raises(UpdateError) as error:
        UpdateService().prepare(scenario.info, chunks, lambda *_: None, fetch_range=range_server)
    assert error.value.code is UpdateErrorCode.INSUFFICIENT_SPACE
    assert error.value.context["available"] == available
    assert error.value.context["required"] > scenario.target_size + helper.stat().st_size

    assert not chunks.iterated
    assert len(range_server.calls) == 1
    assert _update_roots(scenario) == []


def test_prepare_incremental_does_not_fallback_on_staging_write_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    range_server = FakeRange(scenario)
    chunks = LazyChunks(scenario.full_archive)
    updates = scenario.updates_dir
    calls = 0

    def failing_open(path: Path, mode: str = "r") -> object:
        nonlocal calls
        if path.name == "keep.txt" and updates in path.parents:
            calls += 1
            raise OSError(28, "No space left on device")
        return open(path, mode)  # noqa: PTH123

    with monkeypatch.context() as context:
        context.setattr(Path, "open", failing_open)
        with pytest.raises(UpdateError) as error:
            UpdateService().prepare(scenario.info, chunks, lambda *_: None, fetch_range=range_server)
        assert error.value.code is UpdateErrorCode.STAGING_FAILED
        assert isinstance(error.value.__cause__, OSError)

    assert calls == 1
    assert not chunks.iterated
    assert len(range_server.calls) == 1
    assert _update_roots(scenario) == []


@pytest.mark.parametrize(
    "mode",
    ["before-start", "index-progress", "payload-progress", "range-interrupted", "progress-interrupted"],
)
def test_prepare_incremental_cancellation_stops_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    state = {"cancelled": mode == "before-start"}
    if mode == "range-interrupted":
        range_server = FakeRange(
            scenario,
            error=lambda _url, offset, _length, _total: UpdateCancelled() if offset else None,
        )
    else:
        range_server = FakeRange(scenario, chunk_size=3)
    chunks = LazyChunks(scenario.full_archive)
    events: list[tuple[DownloadPhase, int, int]] = []

    def progress(phase: DownloadPhase, downloaded: int, total: int) -> None:
        events.append((phase, downloaded, total))
        cancelling = mode == f"{phase}-progress"
        if cancelling and downloaded:
            state["cancelled"] = True
        elif mode == "progress-interrupted" and downloaded:
            raise UpdateCancelled

    with cancellation_scope(lambda: state["cancelled"]), pytest.raises(UpdateCancelled):
        UpdateService().prepare(
            scenario.info,
            chunks,
            progress,
            fetch_range=range_server,
        )

    assert not chunks.iterated
    assert _update_roots(scenario) == []
    if mode == "before-start":
        assert range_server.calls == []
    elif mode in {"index-progress", "progress-interrupted"}:
        assert len(range_server.calls) == 1
    else:
        assert len(range_server.calls) == 2
    if mode == "index-progress":
        assert range_server.closed == 1
    elif mode == "payload-progress":
        assert range_server.closed == 2


@pytest.mark.parametrize("use_delta", [True, False])
def test_cancel_at_handoff_removes_completed_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_delta: bool
) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    chunks = LazyChunks(scenario.full_archive)
    validated = False
    validate = UpdateService._validate_package

    def cancel_after_validation(info: UpdateInfo, payload_dir: Path, package: PackageManifest) -> None:
        nonlocal validated
        validate(info, payload_dir, package)
        validated = True

    monkeypatch.setattr(UpdateService, "_validate_package", staticmethod(cancel_after_validation))
    with cancellation_scope(lambda: validated), pytest.raises(UpdateCancelled):
        UpdateService().prepare(
            scenario.info, chunks, lambda *_: None, fetch_range=FakeRange(scenario) if use_delta else None
        )
    assert chunks.iterated != use_delta
    assert _update_roots(scenario) == []


def test_cancel_wins_over_range_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    chunks = LazyChunks(scenario.full_archive)
    cancelled = False

    def fail(_url: str, _offset: int, _length: int, _total: int) -> OSError:
        nonlocal cancelled
        cancelled = True
        return OSError("connection closed")

    with cancellation_scope(lambda: cancelled), pytest.raises(UpdateCancelled):
        UpdateService().prepare(scenario.info, chunks, lambda *_: None, fetch_range=FakeRange(scenario, error=fail))
    assert not chunks.iterated
    assert _update_roots(scenario) == []


@pytest.mark.parametrize("source", ["local", "gzip", "zip", "tar.gz"])
def test_cancel_during_staging_removes_partial_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    block_size = 256 * 1024
    monkeypatch.setattr(incremental, "CHUNK_SIZE", block_size)
    monkeypatch.setattr(archive_module, "EXTRACT_CHUNK_SIZE", block_size)
    path = "_internal/keep.txt" if source == "local" else EXECUTABLE
    content = hashlib.shake_128(b"test archive").digest(3 * block_size)
    files = _default_target_files() | {path: content}
    scenario = _configure(tmp_path, monkeypatch, target_files=files, local_files=DEFAULT_LOCAL_FILES | {path: content})
    info = scenario.info
    archive = scenario.full_archive
    if source == "tar.gz":
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
            for name, data in files.items():
                member = tarfile.TarInfo(f"{APP_NAME}/{name}")
                member.size = len(data)
                bundle.addfile(member, io.BytesIO(data))
        archive = buffer.getvalue()
        asset = ReleaseAssetSpec(name="pkg.tar.gz", size=len(archive), sha256=_sha256(archive))
        info = replace(info, asset=asset)
    incremental_update = source in {"gzip", "local"}
    if not incremental_update:
        info = replace(info, update_data_url=None)
    chunks = LazyChunks(archive, chunk_size=len(archive))
    ranges = FakeRange(scenario, chunk_size=len(scenario.update_data))

    def partial_output() -> bool:
        for root in _update_roots(scenario):
            target = root / "staging" / APP_NAME / path
            if target.is_file() and 0 < target.stat().st_size < len(content):
                return True
        return False

    with cancellation_scope(partial_output), pytest.raises(UpdateCancelled):
        UpdateService().prepare(info, chunks, lambda *_: None, fetch_range=ranges)
    assert chunks.iterated != incremental_update
    assert _update_roots(scenario) == []


def test_prepare_full_fallback_cancellation_stops_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    range_server = FakeRange(
        scenario,
        transform=lambda offset, _length, data: bytes([data[0] ^ 1]) + data[1:] if offset == 0 else data,
    )
    chunks = LazyChunks(scenario.full_archive, chunk_size=5)
    state = {"cancelled": False}
    events: list[tuple[DownloadPhase, int, int]] = []

    def progress(phase: DownloadPhase, downloaded: int, total: int) -> None:
        events.append((phase, downloaded, total))
        if phase is DownloadPhase.FULL and downloaded:
            state["cancelled"] = True

    with cancellation_scope(lambda: state["cancelled"]), pytest.raises(UpdateCancelled):
        UpdateService().prepare(
            scenario.info,
            chunks,
            progress,
            fetch_range=range_server,
        )

    assert chunks.iterated
    assert chunks.calls == 1
    assert len(range_server.calls) == 1
    assert _update_roots(scenario) == []


def test_prepare_full_falls_back_only_once_when_full_download_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    range_server = FakeRange(
        scenario,
        transform=lambda offset, _length, data: bytes([data[0] ^ 1]) + data[1:] if offset == 0 else data,
    )
    chunks = LazyChunks(scenario.full_archive, error=UpdateErrorCode.HTTP_STATUS.error(status=503))

    with pytest.raises(UpdateError) as error:
        UpdateService().prepare(scenario.info, chunks, lambda *_: None, fetch_range=range_server)
    assert error.value.code is UpdateErrorCode.HTTP_STATUS
    assert error.value.context == {"status": 503}

    assert chunks.iterated
    assert chunks.calls == 1
    assert len(range_server.calls) == 1
    assert _update_roots(scenario) == []


@pytest.mark.parametrize(
    ("failure", "code", "level"),
    [
        (IncrementalErrorCode.BASELINE_UNAVAILABLE.error(), IncrementalErrorCode.BASELINE_UNAVAILABLE, "DEBUG"),
        (IncrementalErrorCode.RANGE_UNSUPPORTED.error(), IncrementalErrorCode.RANGE_UNSUPPORTED, "INFO"),
        (
            OSError(5, "https://user:password@github.com/file?signature=private-value", "private-path"),
            IncrementalErrorCode.RANGE_FAILED,
            "WARNING",
        ),
    ],
)
def test_fallback_logs_safe_reason_without_interrupting_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception, code: IncrementalErrorCode, level: str
) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    chunks = LazyChunks(scenario.full_archive)
    messages: list[str] = []
    sink = logger.add(
        messages.append,
        level="DEBUG",
        filter=lambda record: record["extra"].get("fallback") == "full",
        format="{level}:{extra[code]}:{message}",
        diagnose=False,
        backtrace=False,
    )
    try:
        prepared = UpdateService().prepare(
            scenario.info, chunks, lambda *_: None, fetch_range=FakeRange(scenario, error=lambda *_: failure)
        )
    finally:
        logger.remove(sink)
    assert prepared.archive_path is not None
    assert chunks.calls == 1
    assert len(messages) == 1
    assert messages[0].startswith(f"{level}:{code.value}:")
    assert "private-value" not in messages[0]
    assert "password" not in messages[0]
    if isinstance(failure, OSError):
        assert "errno=5" in messages[0]
        assert "private-path" not in messages[0]


def test_prepare_direct_full_cancellation_from_chunks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    info = replace(scenario.info, update_data_url=None)
    chunks = LazyChunks(
        scenario.full_archive,
        error=UpdateCancelled(),
        error_after=1,
    )
    range_server = FakeRange(scenario)

    with pytest.raises(UpdateCancelled):
        UpdateService().prepare(info, chunks, lambda *_: None, fetch_range=range_server)

    assert chunks.calls == 1
    assert range_server.calls == []
    assert _update_roots(scenario) == []


def test_prepare_incremental_validates_index_paths_before_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = _configure(tmp_path, monkeypatch)
    unsafe = FileEntry.model_construct(path="../outside.txt", size=1, sha256=_sha256(b"x"), mode=0)
    platform = PlatformIndex.model_construct(
        files=[unsafe],
        segments=[],
        baselines=[Baseline(version=LOCAL_VERSION, commit=LOCAL_COMMIT, segment_count=0)],
    )
    index = UpdateDataIndex.model_construct(
        format=1,
        version=TARGET_VERSION,
        commit=TARGET_COMMIT,
        platforms={scenario.platform: platform},
    )

    # Supply an invalid wire index with a matching digest. Discovery must never write it.
    header = encode_index(index)
    spec = UpdateDataSpec(
        name="update-data.bin",
        format=1,
        size=len(header),
        sha256=_sha256(header),
        index=DigestSpec(size=len(header), sha256=_sha256(header)),
    )
    scenario.info.manifest.update_data = spec
    full = LazyChunks(scenario.full_archive)
    prepared = UpdateService().prepare(
        scenario.info, full, lambda *_: None, fetch_range=lambda *_: [memoryview(header)]
    )
    assert full.calls == 1
    assert _tree_files(prepared.payload_dir) == scenario.target_files

    assert not (tmp_path / "outside.txt").exists()
