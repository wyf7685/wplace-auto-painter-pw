import gzip
import hashlib

import pytest

from app.update import container
from app.update.container import FileEntry, PlatformIndex, Segment, UpdateDataIndex, decode_index, encode_index
from app.update.model import DigestSpec, UpdateDataSpec, UpdateError, UpdateManifest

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


@pytest.mark.parametrize("ids", [[-1], [1], [0, 0]])
def test_invalid_segment_file_references(ids: list[int]) -> None:
    with pytest.raises(ValueError, match="file reference"):
        _platform("_internal/a", segments=[Segment(offset=0, size=2, sha256=DIGEST, files=ids)])


def test_platforms_cannot_share_a_byte_range() -> None:
    p = _platform("_internal/a", segments=[Segment(offset=0, size=2, sha256=DIGEST, files=[0])])
    with pytest.raises(ValueError, match="Overlapping"):
        UpdateDataIndex(format=1, version="0.4.1", commit=COMMIT, platforms={"windows-x86_64": p, "linux-x86_64": p})


def test_index_only_release_is_bound_to_exact_release_and_asset_size() -> None:
    index = UpdateDataIndex(
        format=1, version="0.4.1", commit=COMMIT, platforms={"linux-x86_64": _platform("_internal/a")}
    )
    header = encode_index(index)
    manifest = _manifest(header)
    assert decode_index(header, manifest) == index
    with pytest.raises(UpdateError, match="checksum"):
        decode_index(bytes([header[0] ^ 1]) + header[1:], manifest)
    with pytest.raises(UpdateError, match="length"):
        decode_index(header, _manifest(header, 1))
    with pytest.raises(UpdateError, match="match release"):
        decode_index(header, manifest.model_copy(update={"commit": "c" * 40}))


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
    with pytest.raises(UpdateError, match="Invalid update index"):
        decode_index(compressed, _manifest(compressed))
