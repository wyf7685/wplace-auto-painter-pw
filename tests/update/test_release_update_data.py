import argparse
import gzip
import hashlib
import io
import json
import stat
import subprocess
import tarfile
import threading
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Self

import pytest

from app.const import APP_NAME
from app.update.container import (
    FileEntry,
    PlatformIndex,
    UpdateDataIndex,
    decode_index,
)
from app.update.errors import IncrementalErrorCode, UpdateError, UpdateErrorCode
from app.update.model import (
    UPDATE_DATA_NAME,
    DigestSpec,
    UpdateDataSpec,
    UpdateManifest,
)
from scripts import release, update_history
from scripts.update_data import UpdateDataBaseline, generate_update_data, load_baseline_release

COMMIT = "a" * 40


def noisy_bytes(size: int, seed: int) -> bytes:
    output = bytearray()
    counter = 0
    while len(output) < size:
        output.extend(hashlib.sha256(f"{seed}:{counter}".encode()).digest())
        counter += 1
    return bytes(output[:size])


def platform_files(platform: str, internal: Mapping[str, bytes]) -> dict[str, bytes]:
    executable = f"{APP_NAME}.exe" if platform.startswith("windows") else APP_NAME
    return {
        executable: b"exe-content",
        "package-manifest.json": b'{"version":"0.3.5"}\n',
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
) -> tuple[dict[str, Path], dict[str, dict[str, FileEntry]]]:
    root.mkdir(parents=True, exist_ok=True)
    archives: dict[str, Path] = {}
    entries: dict[str, dict[str, FileEntry]] = {}
    for platform, suffix in release.PLATFORM_SUFFIXES.items():
        path = root / f"{APP_NAME}-v{version}-{platform}{suffix}"
        entries[platform] = write_test_archive(path, platform_files(platform, internal))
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
            for platform, suffix in release.PLATFORM_SUFFIXES.items()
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


@pytest.mark.parametrize(("previous", "percent"), [(True, 60), (False, 40)])
@pytest.mark.parametrize("over_budget", [False, True])
def test_layer_budget_exact_byte_boundary(tmp_path: Path, previous: bool, percent: int, over_budget: bool) -> None:
    platform = "windows-x86_64"
    path = tmp_path / "release.zip"
    data = noisy_bytes(4096, 1)
    entries = write_test_archive(path, platform_files(platform, {"changed.bin": data}))
    old = make_baseline_index("0.3.4", "b" * 40, {platform: entries}, frozenset({"_internal/changed.bin"}))
    layer_size = len(gzip.compress(data, compresslevel=6, mtime=0))
    # Pad the complete ZIP to the smallest size that admits this layer, or one byte less.
    full_size = (layer_size * 100 + percent - 1) // percent - int(over_budget)
    with zipfile.ZipFile(path, "a") as archive:
        archive.comment = b"x" * (full_size - path.stat().st_size)
    assert path.stat().st_size == full_size
    spec = generate_update_data(
        "0.3.5", COMMIT, {platform: path}, [UpdateDataBaseline(old, previous)], output_dir=tmp_path
    )
    _, index = read_generated(tmp_path, "0.3.5", COMMIT, spec)
    assert spec.size - spec.index.size == (0 if over_budget else layer_size)
    assert [base.version for base in index.platforms[platform].baselines] == ([] if over_budget else ["0.3.4"])


def test_dual_budget_accepts_previous_and_free_baselines_over_older_budget(tmp_path: Path) -> None:
    version = "0.3.5"
    internal = {
        "changed.bin": noisy_bytes(50_000, 1),
        "older.bin": noisy_bytes(30_000, 2),
        "keep.bin": noisy_bytes(20_000, 3),
    }
    archives, entries = build_release_archives(tmp_path, version, internal)
    previous = UpdateDataBaseline(
        make_baseline_index("0.3.4", "b" * 40, entries, frozenset({"_internal/changed.bin"})),
        previous=True,
    )
    older = UpdateDataBaseline(
        make_baseline_index("0.3.3", "c" * 40, entries, frozenset({"_internal/older.bin"})),
    )
    free = UpdateDataBaseline(
        make_baseline_index("0.3.2", "d" * 40, entries, frozenset({"_internal/changed.bin"})),
    )

    output = tmp_path / "output"
    spec = generate_update_data(version, COMMIT, archives, [previous, older, free], output_dir=output)
    raw, index = read_generated(output, version, COMMIT, spec)

    for platform in release.PLATFORM_SUFFIXES:
        platform_index = index.platforms[platform]
        assert [baseline.version for baseline in platform_index.baselines] == ["0.3.4", "0.3.2"]
        assert [baseline.segment_count for baseline in platform_index.baselines] == [1, 1]
        assert len(platform_index.segments) == 1
        segment = platform_index.segments[0]
        assert platform_index.files[segment.files[0]].path == "_internal/changed.bin"

    segments = sorted((segment for p in index.platforms.values() for segment in p.segments), key=lambda s: s.offset)
    assert len(segments) == 2
    assert segments[0].offset == 0
    assert segments[1].offset == segments[0].size
    assert spec.size == spec.index.size + sum(segment.size for segment in segments)
    assert len(raw) == spec.size


def test_covered_baselines_use_shortest_required_prefix(tmp_path: Path) -> None:
    archives, entries = build_release_archives(
        tmp_path, "0.3.5", {"a": noisy_bytes(1000, 1), "b": noisy_bytes(2000, 2), "keep": noisy_bytes(20000, 3)}
    )
    baselines = [
        UpdateDataBaseline(
            make_baseline_index(
                f"0.3.{version}", str(version) * 40, entries, frozenset(f"_internal/{n}" for n in names)
            ),
            previous=version == 4,
        )
        for version, names in [(4, "a"), (3, "ab"), (2, "a"), (1, ""), (0, "b")]
    ]
    spec = generate_update_data("0.3.5", COMMIT, archives, baselines, output_dir=tmp_path)
    _, index = read_generated(tmp_path, "0.3.5", COMMIT, spec)
    for platform in index.platforms.values():
        assert [base.segment_count for base in platform.baselines] == [1, 2, 1, 0, 2]
        assert len(platform.segments) == 2


def test_missing_previous_index_does_not_transfer_sixty_percent_budget(tmp_path: Path) -> None:
    version = "0.3.5"
    internal = {
        "changed.bin": noisy_bytes(50_000, 1),
        "older.bin": noisy_bytes(30_000, 2),
        "keep.bin": noisy_bytes(20_000, 3),
    }
    archives, entries = build_release_archives(tmp_path, version, internal)
    baseline = UpdateDataBaseline(
        make_baseline_index("0.3.3", "c" * 40, entries, frozenset({"_internal/changed.bin"})),
        previous=False,
    )

    output = tmp_path / "output"
    spec = generate_update_data(version, COMMIT, archives, [baseline], output_dir=output)
    _, index = read_generated(output, version, COMMIT, spec)
    for platform_index in index.platforms.values():
        assert platform_index.segments == []
        assert platform_index.baselines == []


def test_older_baselines_share_cumulative_forty_percent_budget(tmp_path: Path) -> None:
    version = "0.3.5"
    internal = {
        "first.bin": noisy_bytes(20_000, 1),
        "second.bin": noisy_bytes(30_000, 2),
        "keep.bin": noisy_bytes(50_000, 3),
    }
    archives, entries = build_release_archives(tmp_path, version, internal)
    first = UpdateDataBaseline(
        make_baseline_index("0.3.4", "b" * 40, entries, frozenset({"_internal/first.bin"})),
    )
    second = UpdateDataBaseline(
        make_baseline_index("0.3.3", "c" * 40, entries, frozenset({"_internal/second.bin"})),
    )

    output = tmp_path / "output"
    spec = generate_update_data(version, COMMIT, archives, [first, second], output_dir=output)
    _, index = read_generated(output, version, COMMIT, spec)
    for platform_index in index.platforms.values():
        assert [baseline.version for baseline in platform_index.baselines] == ["0.3.4"]
        assert len(platform_index.segments) == 1
        assert platform_index.files[platform_index.segments[0].files[0]].path == "_internal/first.bin"


def test_deterministic_gzip6_layer_and_tar_modes(tmp_path: Path) -> None:
    version = "0.3.5"
    executable = APP_NAME
    files = {
        executable: b"exe",
        "package-manifest.json": b"{}\n",
        "_internal/a.bin": noisy_bytes(1234, 1),
        "_internal/b.bin": noisy_bytes(800, 2),
        "_internal/keep.bin": noisy_bytes(5000, 3),
    }
    modes = {"_internal/a.bin": 0o755, "package-manifest.json": 0o600}
    archive = tmp_path / f"{APP_NAME}-v{version}-linux-x86_64.tar.gz"
    entries = write_test_archive(archive, files, modes=modes)
    old = make_baseline_index(
        "0.3.4",
        "b" * 40,
        {"linux-x86_64": entries},
        frozenset({"_internal/a.bin", "_internal/b.bin"}),
    )

    first_output = tmp_path / "first"
    second_output = tmp_path / "second"
    baselines = [UpdateDataBaseline(old, previous=True)]
    first_spec = generate_update_data(version, COMMIT, {"linux-x86_64": archive}, baselines, output_dir=first_output)
    second_spec = generate_update_data(version, COMMIT, {"linux-x86_64": archive}, baselines, output_dir=second_output)

    first_raw = (first_output / UPDATE_DATA_NAME).read_bytes()
    assert first_raw == (second_output / UPDATE_DATA_NAME).read_bytes()
    assert first_spec == second_spec
    raw, index = read_generated(first_output, version, COMMIT, first_spec)
    assert raw == first_raw
    platform_index = index.platforms["linux-x86_64"]
    assert platform_index.files[0].path == "_internal/a.bin"
    assert platform_index.files[0].mode == 0o755
    assert next(entry for entry in platform_index.files if entry.path == "package-manifest.json").mode == 0o600
    assert len(platform_index.segments) == 1
    segment = platform_index.segments[0]
    assert [platform_index.files[number].path for number in segment.files] == [
        "_internal/a.bin",
        "_internal/b.bin",
    ]
    expected = gzip.compress(files["_internal/a.bin"] + files["_internal/b.bin"], compresslevel=6, mtime=0)
    actual = raw[first_spec.index.size + segment.offset : first_spec.index.size + segment.offset + segment.size]
    assert actual == expected
    assert hashlib.sha256(actual).hexdigest() == segment.sha256


def test_linux_zero_mode_and_empty_directories_survive_index_and_layers(tmp_path: Path) -> None:
    platform = "linux-x86_64"
    archive = tmp_path / "linux.tar.gz"
    archives = {platform: archive}
    files = platform_files(platform, {"private": b"secret", "keep": noisy_bytes(4096, 1)})
    with tarfile.open(archive, "w:gz") as bundle:
        for name, data in files.items():
            member = tarfile.TarInfo(f"{APP_NAME}/{name}")
            member.size = len(data)
            member.mode = 0 if name == "_internal/private" else 0o644
            bundle.addfile(member, io.BytesIO(data))
        for name in ("_internal/z", "_internal/a/b/c", "_internal/a", "_internal"):
            directory = tarfile.TarInfo(f"{APP_NAME}/{name}")
            directory.type = tarfile.DIRTYPE
            bundle.addfile(directory)

    spec = generate_update_data("0.3.5", COMMIT, archives, output_dir=tmp_path)
    _, index = read_generated(tmp_path, "0.3.5", COMMIT, spec)
    first = index.platforms[platform]
    assert first.empty_dirs == ["_internal/a/b/c", "_internal/z"]
    private = next(entry for entry in first.files if entry.path == "_internal/private")
    assert private.mode == 0

    private.mode = 0o644
    first.empty_dirs = []
    spec = generate_update_data(
        "0.3.6", "b" * 40, archives, [UpdateDataBaseline(index, previous=True)], output_dir=tmp_path
    )
    _, next_index = read_generated(tmp_path, "0.3.6", "b" * 40, spec)
    target = next_index.platforms[platform]
    assert target.empty_dirs == ["_internal/a/b/c", "_internal/z"]
    assert [(target.files[i].path, target.files[i].mode) for i in target.segments[0].files] == [
        ("_internal/private", 0)
    ]


def test_empty_file_is_inventoried(tmp_path: Path) -> None:
    version = "0.3.5"
    files = platform_files("linux-x86_64", {})
    files["_internal/empty.txt"] = b""
    archive = tmp_path / f"{APP_NAME}-v{version}-linux-x86_64.tar.gz"
    write_test_archive(archive, files)
    output = tmp_path / "output"
    spec = generate_update_data(version, COMMIT, {"linux-x86_64": archive}, output_dir=output)
    _, index = read_generated(output, version, COMMIT, spec)
    empty = next(entry for entry in index.platforms["linux-x86_64"].files if entry.path == "_internal/empty.txt")
    assert empty.size == 0
    assert empty.sha256 == hashlib.sha256(b"").hexdigest()


@pytest.mark.parametrize(
    ("kind", "pattern"),
    [
        ("traversal", "Unsafe archive member"),
        ("absolute", "Unsafe archive member"),
        ("unmanaged", "Unsafe or unmanaged"),
        ("reserved", "Unsafe archive member"),
        ("invalid_char", "Unsafe or unmanaged"),
        ("colon", "Unsafe archive member"),
        ("outside_root", "outside the package root"),
        ("symlink", "symbolic link"),
        ("duplicate_case", "Duplicate or colliding"),
    ],
)
def test_generate_rejects_unsafe_zip_entries(tmp_path: Path, kind: str, pattern: str) -> None:
    archive = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        if kind == "traversal":
            bundle.writestr("../escape.txt", b"x")
        elif kind == "absolute":
            bundle.writestr("/absolute.txt", b"x")
        elif kind == "unmanaged":
            bundle.writestr(f"{APP_NAME}/data/config.json", b"x")
        elif kind == "reserved":
            bundle.writestr(f"{APP_NAME}/_internal/CON", b"x")
        elif kind == "invalid_char":
            bundle.writestr(f"{APP_NAME}/_internal/a<b", b"x")
        elif kind == "colon":
            bundle.writestr(f"{APP_NAME}/_internal/file:stream", b"x")
        elif kind == "outside_root":
            bundle.writestr("other/file.txt", b"x")
        elif kind == "symlink":
            info = zipfile.ZipInfo(f"{APP_NAME}/_internal/link")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            bundle.writestr(info, "target")
        else:
            bundle.writestr(f"{APP_NAME}/_internal/A", b"x")
            bundle.writestr(f"{APP_NAME}/_internal/a", b"y")

    output = tmp_path / "output"
    with pytest.raises(ValueError, match=pattern):
        generate_update_data("0.3.5", COMMIT, {"windows-x86_64": archive}, output_dir=output)
    assert not (output / UPDATE_DATA_NAME).exists()


@pytest.mark.parametrize(
    ("kind", "pattern"),
    [
        ("traversal", "Unsafe archive member"),
        ("unmanaged", "Unsafe or unmanaged"),
        ("backslash", "Unsafe archive member"),
        ("symlink", "link"),
        ("hardlink", "link"),
        ("directory", "Unmanaged archive directory"),
    ],
)
def test_generate_rejects_unsafe_tar_entries(tmp_path: Path, kind: str, pattern: str) -> None:
    archive = tmp_path / "unsafe.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        if kind == "traversal":
            info = tarfile.TarInfo(f"{APP_NAME}/../escape.txt")
            info.size = 1
            bundle.addfile(info, io.BytesIO(b"x"))
        elif kind == "unmanaged":
            info = tarfile.TarInfo(f"{APP_NAME}/data/config.json")
            info.size = 1
            bundle.addfile(info, io.BytesIO(b"x"))
        elif kind == "backslash":
            info = tarfile.TarInfo(f"{APP_NAME}/_internal/a\\b")
            info.size = 1
            bundle.addfile(info, io.BytesIO(b"x"))
        elif kind in {"symlink", "hardlink"}:
            info = tarfile.TarInfo(f"{APP_NAME}/_internal/link")
            info.type = tarfile.SYMTYPE if kind == "symlink" else tarfile.LNKTYPE
            info.linkname = "target"
            bundle.addfile(info)
        else:
            info = tarfile.TarInfo(f"{APP_NAME}/data")
            info.type = tarfile.DIRTYPE
            bundle.addfile(info)

    output = tmp_path / "output"
    with pytest.raises(ValueError, match=pattern):
        generate_update_data("0.3.5", COMMIT, {"linux-x86_64": archive}, output_dir=output)
    assert not (output / UPDATE_DATA_NAME).exists()


def test_offline_release_folder_workflow(tmp_path: Path) -> None:
    first_archives, _ = build_release_archives(
        tmp_path / "first",
        "0.3.5",
        {"changed.bin": noisy_bytes(2_000, 1), "keep.bin": noisy_bytes(50_000, 2)},
    )
    first_output = tmp_path / "release-0.3.5"
    first_spec = generate_update_data("0.3.5", "b" * 40, first_archives, output_dir=first_output)
    first_manifest = make_manifest("0.3.5", "b" * 40, first_spec)
    (first_output / "update-manifest.json").write_text(first_manifest.model_dump_json(), encoding="utf-8")

    second_archives, _ = build_release_archives(
        tmp_path / "second",
        "0.3.6",
        {"changed.bin": noisy_bytes(2_000, 3), "keep.bin": noisy_bytes(50_000, 2)},
    )
    baseline = load_baseline_release(first_output, previous=True)
    second_output = tmp_path / "release-0.3.6"
    second_spec = generate_update_data("0.3.6", "c" * 40, second_archives, [baseline], output_dir=second_output)
    _, index = read_generated(second_output, "0.3.6", "c" * 40, second_spec)
    for platform_index in index.platforms.values():
        assert [item.version for item in platform_index.baselines] == ["0.3.5"]
        assert len(platform_index.segments) == 1
        assert platform_index.files[platform_index.segments[0].files[0]].path == "_internal/changed.bin"


def init_release_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    minimum: str,
    protocol: int,
) -> str:
    monkeypatch.setattr(release, "ROOT", tmp_path)
    git = release.run_git
    git("init")
    git("config", "user.name", "Release Test")
    git("config", "user.email", "test@example.org")
    git("config", "commit.gpgsign", "false")
    git("config", "tag.gpgsign", "false")
    project = tmp_path / "pyproject.toml"
    project.write_text(
        f'[project]\nversion = "{version}"\n'
        f'[tool.wplace.update]\nmin_upgrade_version = "{minimum}"\n'
        f"required_updater_protocol = {protocol}\n",
        encoding="utf-8",
    )
    git("add", "pyproject.toml")
    git("commit", "-m", version)
    git("tag", "-a", f"v{version}", "-m", version)
    return git("rev-parse", "HEAD")


def fake_publish(
    monkeypatch: pytest.MonkeyPatch,
    assets: list[release.ReleaseAsset],
) -> tuple[dict[str, dict[str, object]], dict[str, bool]]:
    remote_assets: dict[str, dict[str, object]] = {}
    published = {"value": False}

    def fake_run_gh(
        *arguments: str,
        check: bool = True,
        capture_output: bool = False,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del check, capture_output, timeout
        if arguments[:2] == ("release", "view"):
            payload = {"isDraft": not published["value"], "assets": list(remote_assets.values())}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")
        if arguments[:2] == ("release", "edit"):
            assert all(asset.path.name in remote_assets for asset in assets)
            published["value"] = True
            return subprocess.CompletedProcess(arguments, 0, "", "")
        raise AssertionError(f"Unexpected GitHub CLI call: {arguments}")

    def fake_upload(_release: dict[str, object], asset: release.ReleaseAsset) -> None:
        remote_assets[asset.path.name] = {
            "name": asset.path.name,
            "size": asset.size,
            "digest": asset.digest,
            "state": "uploaded",
        }

    monkeypatch.setattr(release, "run_gh", fake_run_gh)
    monkeypatch.setattr(release, "upload_release_asset_data", fake_upload)
    monkeypatch.setattr(release.time, "sleep", lambda _seconds: None)
    return remote_assets, published


def test_build_manifest_generates_index_only_first_release_cross_platform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    version = "0.3.5"
    commit = init_release_repo(tmp_path, monkeypatch, version, "0.2.0", 1)
    assets_dir = tmp_path / "release"
    assets_dir.mkdir()
    windows_files = platform_files("windows-x86_64", {"windows-only.dll": b"win"})
    linux_files = platform_files("linux-x86_64", {"linux-only.so": b"linux"})
    for platform, suffix, files in [
        ("windows-x86_64", ".zip", windows_files),
        ("linux-x86_64", ".tar.gz", linux_files),
    ]:
        path = assets_dir / f"{APP_NAME}-v{version}-{platform}{suffix}"
        write_test_archive(path, files)

    release.build_manifest(
        argparse.Namespace(
            assets_dir=assets_dir,
            output=assets_dir / "update-manifest.json",
            tag=f"v{version}",
            commit=commit,
        )
    )
    manifest = UpdateManifest.model_validate_json((assets_dir / "update-manifest.json").read_text("utf-8"))
    assert manifest.update_data is not None
    assert manifest.update_data.name == UPDATE_DATA_NAME
    assert manifest.update_data.format == 1
    assert manifest.update_data.index.size == manifest.update_data.size
    raw, index = read_generated(assets_dir, version, commit, manifest.update_data)
    assert len(raw) == manifest.update_data.size
    assert list(index.platforms) == list(release.PLATFORM_SUFFIXES)
    for platform, expected, forbidden in [
        ("windows-x86_64", "_internal/windows-only.dll", "_internal/linux-only.so"),
        ("linux-x86_64", "_internal/linux-only.so", "_internal/windows-only.dll"),
    ]:
        platform_index = index.platforms[platform]
        paths = {entry.path for entry in platform_index.files}
        assert expected in paths
        assert forbidden not in paths
        if platform == "windows-x86_64":
            assert all(entry.mode is None for entry in platform_index.files)
        assert platform_index.segments == []
        assert platform_index.baselines == []

    asset_names = [asset.path.name for asset in release.get_release_assets(assets_dir)]
    assert UPDATE_DATA_NAME in asset_names
    remote_assets, published = fake_publish(monkeypatch, release.get_release_assets(assets_dir))
    release.publish_release(argparse.Namespace(assets_dir=assets_dir, tag=f"v{version}"))
    assert UPDATE_DATA_NAME in remote_assets
    assert published["value"] is True


@pytest.mark.parametrize("source", ["tool = false", "[tool]\nwplace = false", "project = false\n[tool.wplace.update]"])
def test_invalid_history_tables_do_not_block_older_releases(monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    current = release.UpdateDeclaration(version="0.3.5", min_upgrade_version="0.2.0", required_updater_protocol=1)
    seen: list[str] = []

    def git(*args: str) -> str:
        if args[0] == "tag":
            return "v0.3.4\nv0.3.3"
        if "v0.3.4" in args[1]:
            return source
        return (
            '[project]\nversion="0.3.3"\n[tool.wplace.update]\nmin_upgrade_version="0.2.0"\nrequired_updater_protocol=1'
        )

    def read(tag: str, _: release.UpdateDeclaration) -> None:
        seen.append(tag)

    monkeypatch.setattr(release, "run_git", git)
    monkeypatch.setattr(release, "read_eligible_release", read)
    assert release.collect_update_data_baselines(current) == []
    assert seen == ["v0.3.3"]


def test_baseline_scanner_marks_only_previous_actual_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del tmp_path
    current = release.UpdateDeclaration(version="0.3.5", min_upgrade_version="0.2.0", required_updater_protocol=1)
    versions = ["v0.3.4", "v0.3.3"]

    def fake_run_git(*arguments: str) -> str:
        if arguments[0] == "tag":
            return "\n".join([*versions, "v0.3.5"])
        if arguments[0] == "show":
            return arguments[1].split(":")[0].removeprefix("refs/tags/")
        raise AssertionError(arguments)

    def fake_parse(source: str) -> release.UpdateDeclaration:
        version = source.removeprefix("v")
        return release.UpdateDeclaration(version=version, min_upgrade_version="0.2.0", required_updater_protocol=1)

    index = make_baseline_index(
        "0.3.4",
        "b" * 40,
        {"linux-x86_64": {"package-manifest.json": FileEntry(path="package-manifest.json", size=1, sha256="c" * 64)}},
        frozenset(),
    )
    spec = UpdateDataSpec(
        name=UPDATE_DATA_NAME,
        format=1,
        size=200,
        sha256="d" * 64,
        index=DigestSpec(size=100, sha256="e" * 64),
    )
    manifests: dict[str, UpdateManifest] = {
        "v0.3.4": make_manifest("0.3.4", "b" * 40),
        "v0.3.3": make_manifest("0.3.3", "e" * 40, spec),
    }
    release_metadata: dict[str, dict[str, object]] = {
        "v0.3.4": {},
        "v0.3.3": {
            "assets": [
                {
                    "name": UPDATE_DATA_NAME,
                    "state": "uploaded",
                    "size": spec.size,
                    "digest": f"sha256:{spec.sha256}",
                }
            ]
        },
    }
    fetched: list[str] = []

    def fake_read(tag: str, _candidate: release.UpdateDeclaration) -> tuple[dict[str, object], UpdateManifest]:
        return release_metadata[tag], manifests[tag]

    def fake_fetch(tag: str, manifest: UpdateManifest) -> UpdateDataIndex:
        fetched.append(tag)
        return index.model_copy(update={"version": manifest.version, "commit": manifest.commit})

    monkeypatch.setattr(release, "run_git", fake_run_git)
    monkeypatch.setattr(release, "parse_declaration", fake_parse)
    monkeypatch.setattr(release, "read_eligible_release", fake_read)
    monkeypatch.setattr(release, "fetch_update_data_index", fake_fetch)

    baselines = release.collect_update_data_baselines(current)
    assert fetched == ["v0.3.3"]
    assert [baseline.index.version for baseline in baselines] == ["0.3.3"]
    assert baselines[0].previous is False

    manifests["v0.3.4"] = make_manifest("0.3.4", "b" * 40, spec)
    release_metadata["v0.3.4"] = release_metadata["v0.3.3"]
    baselines = release.collect_update_data_baselines(current)
    assert [baseline.index.version for baseline in baselines] == ["0.3.4", "0.3.3"]
    assert [baseline.previous for baseline in baselines] == [True, False]


@pytest.mark.parametrize("command", ["tag", "show"])
@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("git", 30), OSError("unavailable")])
def test_required_bridge_scan_propagates_git_errors(
    monkeypatch: pytest.MonkeyPatch, command: str, error: Exception
) -> None:
    current = release.UpdateDeclaration(version="0.4.0", min_upgrade_version="0.3.0", required_updater_protocol=2)

    def fake_run_git(*arguments: str) -> str:
        if arguments[0] == command:
            raise error
        assert arguments[0] == "tag"
        return "v0.3.4"

    monkeypatch.setattr(release, "run_git", fake_run_git)
    with pytest.raises(type(error)):
        release.compatible_releases(current)
    assert release.collect_update_data_baselines(current) == []


@pytest.mark.parametrize(
    "failure",
    ["timeout", "io", "git_error", "unsupported", "metadata", "metadata_error", "update_error", "digest", "index"],
)
def test_missing_previous_index_is_not_transferred(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    current = release.UpdateDeclaration(version="0.3.5", min_upgrade_version="0.2.0", required_updater_protocol=1)
    versions = ["v0.3.4", "v0.3.3"]
    git_calls: list[tuple[str, ...]] = []

    def fake_run_git(*arguments: str) -> str:
        git_calls.append(arguments)
        if arguments[0] == "tag":
            return "\n".join([*versions, "v0.3.5"])
        if arguments[0] == "show":
            if arguments[1] == "refs/tags/v0.3.4:pyproject.toml":
                if failure == "timeout":
                    raise subprocess.TimeoutExpired("git", 30)
                if failure == "io":
                    raise OSError("unavailable")
                if failure == "git_error":
                    raise subprocess.CalledProcessError(1, "git")
            return arguments[1].split(":")[0].removeprefix("refs/tags/")
        raise AssertionError(arguments)

    def fake_parse(source: str) -> release.UpdateDeclaration:
        version = source.removeprefix("v")
        return release.UpdateDeclaration(version=version, min_upgrade_version="0.2.0", required_updater_protocol=1)

    spec = UpdateDataSpec(
        name=UPDATE_DATA_NAME,
        format=1,
        size=200,
        sha256="d" * 64,
        index=DigestSpec(size=100, sha256="e" * 64),
    )
    previous_manifest = make_manifest("0.3.4", "b" * 40, None if failure == "unsupported" else spec)
    older_manifest = make_manifest("0.3.3", "e" * 40, spec)
    good_metadata = {
        "assets": [
            {
                "name": UPDATE_DATA_NAME,
                "state": "uploaded",
                "size": spec.size,
                "digest": f"sha256:{spec.sha256}",
            }
        ]
    }
    bad_digest_metadata = {
        "assets": [
            {
                "name": UPDATE_DATA_NAME,
                "state": "uploaded",
                "size": spec.size,
                "digest": f"sha256:{'f' * 64}",
            }
        ]
    }
    manifests = {"v0.3.4": previous_manifest, "v0.3.3": older_manifest}
    release_metadata: dict[str, dict[str, object] | None] = {
        "v0.3.4": None if failure == "metadata" else bad_digest_metadata if failure == "digest" else good_metadata,
        "v0.3.3": good_metadata,
    }
    older_index = make_baseline_index(
        "0.3.3",
        "e" * 40,
        {"linux-x86_64": {"package-manifest.json": FileEntry(path="package-manifest.json", size=1, sha256="c" * 64)}},
        frozenset(),
    )

    def fake_read(tag: str, _candidate: release.UpdateDeclaration) -> tuple[dict[str, object], UpdateManifest] | None:
        if tag == "v0.3.4" and failure == "metadata_error":
            raise RuntimeError("release metadata unavailable")
        release_data = release_metadata[tag]
        if release_data is None:
            return None
        return release_data, manifests[tag]

    def fake_fetch(tag: str, manifest: UpdateManifest) -> UpdateDataIndex:
        if tag == "v0.3.4" and failure == "update_error":
            raise UpdateErrorCode.INVALID_URL.error()
        if tag == "v0.3.4" and failure == "index":
            raise IncrementalErrorCode.INDEX_CHECKSUM_MISMATCH.error()
        return older_index.model_copy(update={"version": manifest.version, "commit": manifest.commit})

    monkeypatch.setattr(release, "run_git", fake_run_git)
    monkeypatch.setattr(release, "parse_declaration", fake_parse)
    monkeypatch.setattr(release, "read_eligible_release", fake_read)
    monkeypatch.setattr(release, "fetch_update_data_index", fake_fetch)

    baselines = release.collect_update_data_baselines(current)
    assert ("tag", "--merged", "refs/tags/v0.3.5", "--list", "v*") in git_calls
    assert [baseline.index.version for baseline in baselines] == ["0.3.3"]
    assert baselines[0].previous is False


def test_baseline_scanner_skips_tag_with_mismatched_static_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = release.UpdateDeclaration(version="0.3.5", min_upgrade_version="0.2.0", required_updater_protocol=1)

    def fake_run_git(*arguments: str) -> str:
        if arguments[0] == "tag":
            return "v0.3.4\nv0.3.3"
        if arguments[0] == "show":
            return arguments[1].split(":")[0].removeprefix("refs/tags/")
        raise AssertionError(arguments)

    def fake_parse(source: str) -> release.UpdateDeclaration:
        version = source.removeprefix("v")
        if version == "0.3.4":
            version = "0.3.3"
        return release.UpdateDeclaration(version=version, min_upgrade_version="0.2.0", required_updater_protocol=1)

    seen: list[str] = []

    def fake_read(tag: str, _candidate: release.UpdateDeclaration) -> None:
        seen.append(tag)

    monkeypatch.setattr(release, "run_git", fake_run_git)
    monkeypatch.setattr(release, "parse_declaration", fake_parse)
    monkeypatch.setattr(release, "read_eligible_release", fake_read)
    assert release.collect_update_data_baselines(current) == []
    assert seen == ["v0.3.3"]


def test_baseline_scanner_limits_to_recent_ten_eligible_releases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del tmp_path
    current = release.UpdateDeclaration(version="0.3.20", min_upgrade_version="0.2.0", required_updater_protocol=1)
    versions = [f"0.3.{number}" for number in range(18, 5, -1)]

    def fake_run_git(*arguments: str) -> str:
        if arguments[0] == "tag":
            return "\n".join(f"v{version}" for version in ["0.3.19", *versions])
        if arguments[0] == "show" and arguments[1] == "refs/tags/v0.3.19:pyproject.toml":
            return "v0.3.18"
        if arguments[0] == "show":
            return arguments[1].split(":")[0].removeprefix("refs/tags/")
        raise AssertionError(arguments)

    def fake_parse(source: str) -> release.UpdateDeclaration:
        version = source.removeprefix("v")
        return release.UpdateDeclaration(version=version, min_upgrade_version="0.2.0", required_updater_protocol=1)

    spec = UpdateDataSpec(
        name=UPDATE_DATA_NAME,
        format=1,
        size=200,
        sha256="d" * 64,
        index=DigestSpec(size=100, sha256="e" * 64),
    )
    metadata: dict[str, object] = {
        "assets": [
            {
                "name": UPDATE_DATA_NAME,
                "state": "uploaded",
                "size": spec.size,
                "digest": f"sha256:{spec.sha256}",
            }
        ]
    }

    def fake_read(tag: str, _candidate: release.UpdateDeclaration) -> tuple[dict[str, object], UpdateManifest]:
        commit = hashlib.sha256(tag.encode()).hexdigest()[:40]
        return metadata, make_manifest(tag.removeprefix("v"), commit, spec)

    def fake_fetch(_tag: str, manifest: UpdateManifest) -> UpdateDataIndex:
        files = {"package-manifest.json": FileEntry(path="package-manifest.json", size=1, sha256="c" * 64)}
        return make_baseline_index(
            manifest.version,
            manifest.commit,
            {"linux-x86_64": files},
            frozenset(),
        )

    monkeypatch.setattr(release, "run_git", fake_run_git)
    monkeypatch.setattr(release, "parse_declaration", fake_parse)
    monkeypatch.setattr(release, "read_eligible_release", fake_read)
    monkeypatch.setattr(release, "fetch_update_data_index", fake_fetch)

    baselines = release.collect_update_data_baselines(current)
    assert [baseline.index.version for baseline in baselines] == versions[:10]
    assert [baseline.previous for baseline in baselines] == [True, *([False] * 9)]

    now = 0.0
    seen: list[str] = []

    def slow_read(tag: str, candidate: release.UpdateDeclaration) -> tuple[dict[str, object], UpdateManifest]:
        nonlocal now
        seen.append(tag)
        if len(seen) == 1:
            now += release.HISTORY_BUDGET_SECONDS - 2
            return fake_read(tag, candidate)
        assert update_history.limit_timeout(30) == 2
        now += 2
        raise subprocess.TimeoutExpired("gh", 2)

    monkeypatch.setattr(release.time, "monotonic", lambda: now)
    monkeypatch.setattr(release, "read_eligible_release", slow_read)
    retained = release.collect_update_data_baselines(current)
    assert seen == ["v0.3.18", "v0.3.17"]
    assert [baseline.index.version for baseline in retained] == ["0.3.18"]
    assert update_history.limit_timeout(30) == 30


def test_range_wait_ends_at_history_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = UpdateDataSpec(
        name=UPDATE_DATA_NAME, format=1, size=8, sha256="a" * 64, index=DigestSpec(size=4, sha256="b" * 64)
    )
    unblock = threading.Event()
    finished = threading.Event()
    timeouts: list[float] = []

    def stalled(*_args: object, timeout: float) -> bytes:
        timeouts.append(timeout)
        unblock.wait(2)
        finished.set()
        return b"data"

    ticks = iter([9.0, 10.0])
    monkeypatch.setattr(update_history.time, "monotonic", lambda: next(ticks, 10.0))
    monkeypatch.setattr(update_history, "fetch_index_range", stalled)
    try:
        with update_history.deadline.set(10.0), pytest.raises(TimeoutError):
            update_history._read_index("https://github.com/owner/repo", spec)
    finally:
        unblock.set()
    assert finished.wait(2)
    assert timeouts == [1.0]


def test_fetch_index_range_validates_content_range(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    class Response:
        status = 206

        def __init__(self) -> None:
            self.headers = {"Content-Range": "bytes 0-3/10"}

        def read(self, size: int) -> bytes:
            seen["read"] = size
            return b"data"

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class Opener:
        def open(self, request: Any, timeout: int) -> Response:
            seen["range"] = request.get_header("Range")
            seen["timeout"] = timeout
            return Response()

    monkeypatch.setattr(update_history.urllib.request, "build_opener", lambda *_args: Opener())
    assert (
        update_history.fetch_index_range("https://github.com/owner/repo/releases/download/v1/update-data.bin", 0, 4, 10)
        == b"data"
    )
    assert seen == {"read": 5, "range": "bytes=0-3", "timeout": update_history.RANGE_TIMEOUT_SECONDS}


@pytest.mark.parametrize(
    ("status", "content_range", "read_length"),
    [
        (206, "bytes 0-3/11", 4),
        (206, None, 4),
        (200, None, 4),
        (206, "bytes 0-3/10", 2),
        (206, "bytes 0-3/10", 5),
    ],
)
def test_fetch_index_range_rejects_invalid_responses(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    content_range: str | None,
    read_length: int,
) -> None:
    class Response:
        headers = {"Content-Range": content_range} if content_range else {}

        def __init__(self) -> None:
            self.status = status

        def read(self, _size: int) -> bytes:
            return b"x" * read_length

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class Opener:
        def open(self, _request: object, timeout: int) -> Response:
            del timeout
            return Response()

    monkeypatch.setattr(update_history.urllib.request, "build_opener", lambda *_args: Opener())
    with pytest.raises(RuntimeError):
        update_history.fetch_index_range("https://github.com/owner/repo/releases/download/v1/update-data.bin", 0, 4, 10)


def test_trusted_redirect_handler_rejects_untrusted_host() -> None:
    handler = update_history._TrustedRedirectHandler()
    untrusted_url = "https://untrusted.test/signed?token=secret"
    with pytest.raises(UpdateError) as error:
        handler.redirect_request(None, None, 302, "Found", {}, untrusted_url)
    assert error.value.code is UpdateErrorCode.INVALID_URL
    assert error.value.context == {}
    assert untrusted_url not in str(error.value)


def test_fetch_index_range_rejects_untrusted_host_without_logging_url(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("untrusted URL must not be opened")

    monkeypatch.setattr(update_history.urllib.request, "build_opener", fail)
    untrusted_url = "https://untrusted.test/signed?token=secret-token"
    with pytest.raises(UpdateError) as error:
        update_history.fetch_index_range(untrusted_url, 0, 4, 10)
    assert error.value.code is UpdateErrorCode.INVALID_URL
    assert error.value.context == {}
    assert untrusted_url not in str(error.value)
    assert "secret-token" not in str(error.value)


def test_update_data_download_url_rejects_untrusted_asset_url(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = UpdateDataSpec(
        name=UPDATE_DATA_NAME,
        format=1,
        size=200,
        sha256="d" * 64,
        index=DigestSpec(size=100, sha256="e" * 64),
    )
    untrusted_url = "https://untrusted.test/signed?token=secret-token"
    monkeypatch.setattr(
        update_history,
        "_read_release_rest",
        lambda _tag, _run_gh: {
            "tag_name": "v0.3.4",
            "draft": False,
            "prerelease": False,
            "assets": [
                {
                    "name": UPDATE_DATA_NAME,
                    "state": "uploaded",
                    "size": spec.size,
                    "digest": f"sha256:{spec.sha256}",
                    "browser_download_url": untrusted_url,
                }
            ],
        },
    )
    with pytest.raises(UpdateError) as error:
        update_history.update_data_download_url("v0.3.4", spec, release.run_gh)
    assert error.value.code is UpdateErrorCode.INVALID_URL
    assert error.value.context == {}
    assert untrusted_url not in str(error.value)
    assert "secret-token" not in str(error.value)
