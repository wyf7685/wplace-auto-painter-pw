import gzip
import zipfile
from pathlib import Path

import pytest

from scripts.release import package
from scripts.release.update_data import UpdateDataBaseline, generate_update_data, load_baseline_release

from .helpers import (
    COMMIT,
    build_release_archives,
    make_baseline_index,
    make_manifest,
    noisy_bytes,
    platform_files,
    read_generated,
    write_test_archive,
)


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
        make_manifest("0.3.5", COMMIT), {platform: path}, [UpdateDataBaseline(old, previous)], output_dir=tmp_path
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
    spec = generate_update_data(make_manifest(version, COMMIT), archives, [previous, older, free], output_dir=output)
    raw, index = read_generated(output, version, COMMIT, spec)

    for platform in package.PLATFORM_SUFFIXES:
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
    spec = generate_update_data(make_manifest("0.3.5", COMMIT), archives, baselines, output_dir=tmp_path)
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
    spec = generate_update_data(make_manifest(version, COMMIT), archives, [baseline], output_dir=output)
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
    spec = generate_update_data(make_manifest(version, COMMIT), archives, [first, second], output_dir=output)
    _, index = read_generated(output, version, COMMIT, spec)
    for platform_index in index.platforms.values():
        assert [baseline.version for baseline in platform_index.baselines] == ["0.3.4"]
        assert len(platform_index.segments) == 1
        assert platform_index.files[platform_index.segments[0].files[0]].path == "_internal/first.bin"


def test_offline_release_folder_workflow(tmp_path: Path) -> None:
    first_archives, _ = build_release_archives(
        tmp_path / "first",
        "0.3.5",
        {"changed.bin": noisy_bytes(2_000, 1), "keep.bin": noisy_bytes(50_000, 2)},
        commit="b" * 40,
    )
    first_output = tmp_path / "release-0.3.5"
    first_manifest = make_manifest("0.3.5", "b" * 40)
    first_manifest.update_data = generate_update_data(first_manifest, first_archives, output_dir=first_output)
    (first_output / "update-manifest.json").write_text(first_manifest.model_dump_json(), encoding="utf-8")

    second_archives, _ = build_release_archives(
        tmp_path / "second",
        "0.3.6",
        {"changed.bin": noisy_bytes(2_000, 3), "keep.bin": noisy_bytes(50_000, 2)},
        commit="c" * 40,
    )
    baseline = load_baseline_release(first_output, previous=True)
    second_output = tmp_path / "release-0.3.6"
    second_spec = generate_update_data(
        make_manifest("0.3.6", "c" * 40), second_archives, [baseline], output_dir=second_output
    )
    _, index = read_generated(second_output, "0.3.6", "c" * 40, second_spec)
    for platform_index in index.platforms.values():
        assert [item.version for item in platform_index.baselines] == ["0.3.5"]
        assert len(platform_index.segments) == 1
        assert platform_index.files[platform_index.segments[0].files[0]].path == "_internal/changed.bin"
