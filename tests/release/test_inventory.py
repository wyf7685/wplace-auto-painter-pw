import gzip
import hashlib
import io
import stat
import tarfile
import zipfile
from pathlib import Path

import pytest

from app.const import APP_NAME
from app.update.model import (
    UPDATE_DATA_NAME,
)
from scripts.release.update_data import UpdateDataBaseline, generate_update_data

from .helpers import (
    COMMIT,
    make_baseline_index,
    make_manifest,
    noisy_bytes,
    platform_files,
    read_generated,
    write_test_archive,
)


def test_deterministic_gzip6_layer_and_tar_modes(tmp_path: Path) -> None:
    version = "0.3.5"
    executable = APP_NAME
    files = platform_files(
        "linux-x86_64",
        {
            "a.bin": noisy_bytes(1234, 1),
            "b.bin": noisy_bytes(800, 2),
            "keep.bin": noisy_bytes(5000, 3),
        },
    )
    modes = {executable: 0o755, "_internal/a.bin": 0o755, "package-manifest.json": 0o600}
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
    release = make_manifest(version, COMMIT)
    first_spec = generate_update_data(release, {"linux-x86_64": archive}, baselines, output_dir=first_output)
    second_spec = generate_update_data(release, {"linux-x86_64": archive}, baselines, output_dir=second_output)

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
            member.mode = {"_internal/private": 0, APP_NAME: 0o755}.get(name, 0o644)
            bundle.addfile(member, io.BytesIO(data))
        for name in ("_internal/z", "_internal/a/b/c", "_internal/a", "_internal"):
            directory = tarfile.TarInfo(f"{APP_NAME}/{name}")
            directory.type = tarfile.DIRTYPE
            bundle.addfile(directory)

    release = make_manifest("0.3.5", COMMIT)
    spec = generate_update_data(release, archives, output_dir=tmp_path)
    _, index = read_generated(tmp_path, "0.3.5", COMMIT, spec)
    first = index.platforms[platform]
    assert first.empty_dirs == ["_internal/a/b/c", "_internal/z"]
    private = next(entry for entry in first.files if entry.path == "_internal/private")
    assert private.mode == 0

    private.mode = 0o644
    first.empty_dirs = []
    previous = index.model_copy(update={"version": "0.3.4", "commit": "b" * 40})
    spec = generate_update_data(release, archives, [UpdateDataBaseline(previous, previous=True)], output_dir=tmp_path)
    _, next_index = read_generated(tmp_path, release.version, release.commit, spec)
    target = next_index.platforms[platform]
    assert target.empty_dirs == ["_internal/a/b/c", "_internal/z"]
    assert [(target.files[i].path, target.files[i].mode) for i in target.segments[0].files] == [
        ("_internal/private", 0)
    ]


def test_linux_target_requires_owner_execute_before_publication(tmp_path: Path) -> None:
    archive = tmp_path / "linux.tar.gz"
    files = platform_files("linux-x86_64", {"runtime": b"data"})
    write_test_archive(archive, files, modes={APP_NAME: 0o655})
    with pytest.raises(ValueError, match="not executable"):
        generate_update_data(make_manifest("0.3.5", COMMIT), {"linux-x86_64": archive}, output_dir=tmp_path)
    assert not (tmp_path / UPDATE_DATA_NAME).exists()


def test_empty_file_is_inventoried(tmp_path: Path) -> None:
    version = "0.3.5"
    files = platform_files("linux-x86_64", {})
    files["_internal/empty.txt"] = b""
    archive = tmp_path / f"{APP_NAME}-v{version}-linux-x86_64.tar.gz"
    write_test_archive(archive, files, modes={APP_NAME: 0o755})
    output = tmp_path / "output"
    spec = generate_update_data(make_manifest(version, COMMIT), {"linux-x86_64": archive}, output_dir=output)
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
        generate_update_data(make_manifest("0.3.5", COMMIT), {"windows-x86_64": archive}, output_dir=output)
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
        generate_update_data(make_manifest("0.3.5", COMMIT), {"linux-x86_64": archive}, output_dir=output)
    assert not (output / UPDATE_DATA_NAME).exists()
