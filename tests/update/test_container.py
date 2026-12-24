import gzip
import hashlib
import json

import pytest

from app.update import container
from app.update.container import FileEntry, PlatformIndex, Segment, UpdateDataIndex, decode_index, encode_index
from app.update.errors import IncrementalError, IncrementalErrorCode
from app.update.model import DigestSpec, UpdateDataSpec, UpdateManifest

COMMIT = "a" * 40
DIGEST = "b" * 64


def _manifest(header: bytes, payload_size: int = 0) -> UpdateManifest:
    sha = hashlib.sha256(header).hexdigest()
    return UpdateManifest(
        schema_version=1,
        version="0.4.1",
        tag="v0.4.1",
        min_upgrade_version="0.3.0",
        updater_protocol=2,
        commit=COMMIT,
        compatible_releases=[],
        assets={},
        update_data=UpdateDataSpec(
            name="update-data.bin",
            format=1,
            size=len(header) + payload_size,
            sha256=DIGEST,
            index=DigestSpec(size=len(header), sha256=sha),
        ),
    )


def _platform(*paths: str, segments: list[Segment] | None = None) -> PlatformIndex:
    return PlatformIndex(
        files=[FileEntry(path=p, size=0, sha256=DIGEST) for p in paths], segments=segments or [], baselines=[]
    )


@pytest.mark.parametrize(
    "path",
    [
        "../file",
        "/rooted/file",
        "data/users.json",
        "logs/a",
        "_internal/../a",
        "_internal/a:b",
        "_internal/a\\b",
        "_internal/aux.txt",
        "_internal/abc.",
        "_internal/a//b",
        "_internal/*",
    ],
)
def test_reject_unmanaged_or_ambiguous_path(path: str) -> None:
    with pytest.raises(ValueError, match="Unsafe or unmanaged"):
        _platform(path)


@pytest.mark.parametrize("other", ["_internal/Readme", "_internal/README/a"])
def test_case_insensitive_file_and_directory_collisions(other: str) -> None:
    with pytest.raises(ValueError, match=r"Duplicate|collide"):
        _platform("_internal/readme", other)


@pytest.mark.parametrize(
    "directories",
    [
        ["data"],
        ["_internal/../escape"],
        ["_internal/CON"],
        ["_internal/invalid*"],
        ["_internal/dir", "_internal/DIR"],
        ["_internal/dir", "_internal/dir/sub"],
        ["_internal/a"],
        ["_internal/a/b"],
        ["_internal"],
    ],
)
def test_empty_directories_must_be_safe_unique_leaves(directories: list[str]) -> None:
    with pytest.raises(ValueError, match=r"unmanaged|Duplicate|collide"):
        PlatformIndex(files=_platform("_internal/a").files, empty_dirs=directories, segments=[], baselines=[])


@pytest.mark.parametrize("ids", [[-1], [1], [0, 0]])
def test_invalid_segment_file_references(ids: list[int]) -> None:
    with pytest.raises(ValueError, match="file reference"):
        _platform("_internal/a", segments=[Segment(offset=0, size=2, sha256=DIGEST, files=ids)])


def test_platforms_cannot_share_a_byte_range() -> None:
    p = _platform("_internal/a", segments=[Segment(offset=0, size=2, sha256=DIGEST, files=[0])])
    with pytest.raises(ValueError, match="Overlapping"):
        UpdateDataIndex(format=1, version="0.4.1", commit=COMMIT, platforms={"windows-x86_64": p, "linux-x86_64": p})


@pytest.mark.parametrize("extension", [None, {}, {"format": 1, "index": "invalid"}])
def test_unusable_extension_preserves_full_package(extension: object) -> None:
    data = _manifest(b"header").model_dump()
    data["assets"] = {"windows-x86_64": {"name": "app.zip", "size": 100, "sha256": DIGEST}}
    data["update_data"] = extension
    manifest = UpdateManifest.model_validate_json(json.dumps(data), strict=True)
    assert manifest.update_data is None
    assert manifest.assets["windows-x86_64"].sha256 == DIGEST


def test_index_only_release_is_bound_to_exact_release_and_asset_size() -> None:
    index = UpdateDataIndex(
        format=1, version="0.4.1", commit=COMMIT, platforms={"linux-x86_64": _platform("_internal/a")}
    )
    header = encode_index(index)
    manifest = _manifest(header)
    assert decode_index(header, manifest) == index
    with pytest.raises(IncrementalError) as checksum:
        decode_index(bytes([header[0] ^ 1]) + header[1:], manifest)
    assert checksum.value.code is IncrementalErrorCode.INDEX_CHECKSUM_MISMATCH
    with pytest.raises(IncrementalError) as length:
        decode_index(header, _manifest(header, 1))
    assert length.value.code is IncrementalErrorCode.INDEX_LENGTH_MISMATCH
    with pytest.raises(IncrementalError) as release:
        decode_index(header, manifest.model_copy(update={"commit": "c" * 40}))
    assert release.value.code is IncrementalErrorCode.INDEX_RELEASE_MISMATCH


@pytest.mark.parametrize("case", ["truncated", "trailing", "overflow", "corrupt"])
def test_reject_invalid_gzip_stream_even_with_matching_digest(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    compressed = gzip.compress(b"x" * 1024)
    if case == "overflow":
        monkeypatch.setattr(container, "MAX_INDEX_UNPACKED", 1023)
    elif case == "truncated":
        compressed = compressed[:-1]
    elif case == "trailing":
        compressed += gzip.compress(b"")
    else:
        compressed = b"invalid"
    with pytest.raises(IncrementalError) as error:
        decode_index(compressed, _manifest(compressed))
    assert error.value.code is IncrementalErrorCode.INDEX_INVALID


def test_invalid_index_json_does_not_leak_untrusted_input() -> None:
    marker = "untrusted-index-content"
    raw = json.dumps(
        {
            "format": 1,
            "version": "0.4.1",
            "commit": COMMIT,
            "platforms": {
                "linux-x86_64": {
                    "files": [{"path": f"../{marker}", "size": 0, "sha256": DIGEST}],
                    "segments": [],
                    "baselines": [],
                }
            },
        }
    ).encode()
    compressed = gzip.compress(raw)
    with pytest.raises(IncrementalError) as error:
        decode_index(compressed, _manifest(compressed))
    assert error.value.code is IncrementalErrorCode.INDEX_INVALID
    assert marker not in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
