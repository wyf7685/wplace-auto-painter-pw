"""Wire format for update-data.bin: one gzip index followed by independent gzip segments."""

import hashlib
from typing import Literal
lazy import gzip
lazy import zlib

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from app.const import APP_NAME

from .errors import IncrementalErrorCode
from .model import MAX_INDEX_SIZE, STABLE_VERSION, DigestSpec, UpdateManifest, is_safe_filename_segment

MAX_INDEX_UNPACKED = 16 * 1024 * 1024
MAX_TARGET_SIZE = 2 * 1024 * 1024 * 1024


def _is_internal_path(path: str) -> bool:
    return (
        path.startswith("_internal/")
        and not any(char in path for char in '<>"|?*')
        and all(is_safe_filename_segment(part) for part in path.split("/"))
    )


class FileEntry(BaseModel):
    path: str = Field(max_length=4096)
    size: int = Field(ge=0, le=MAX_TARGET_SIZE)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # ZIP has no POSIX mode. A tar mode of 000 must be applied, not skipped.
    mode: int | None = Field(default=None, ge=0, le=0o777)

    @field_validator("path")
    @classmethod
    def validate_path(cls, path: str) -> str:
        if path in {APP_NAME, f"{APP_NAME}.exe", "package-manifest.json"}:
            return path
        if not _is_internal_path(path):
            raise ValueError("Unsafe or unmanaged update file path")
        return path


class Segment(DigestSpec):
    # Relative to the end of the index, so its compressed length never affects the offsets.
    offset: int = Field(ge=0)
    files: list[int] = Field(min_length=1)


class Baseline(BaseModel):
    version: str = Field(pattern=STABLE_VERSION)
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    segment_count: int = Field(ge=0)


class PlatformIndex(BaseModel):
    files: list[FileEntry] = Field(min_length=1)
    # Non-empty directories are implied by their descendants.
    empty_dirs: list[str] = Field(default_factory=list)
    segments: list[Segment]
    baselines: list[Baseline]

    @model_validator(mode="after")
    def validate_layout(self) -> PlatformIndex:
        if sum(f.size for f in self.files) > MAX_TARGET_SIZE:
            raise ValueError("Update target exceeds size limit")
        paths = {f.path.casefold() for f in self.files}
        if len(paths) != len(self.files):
            raise ValueError("Duplicate update path")
        for directory in self.empty_dirs:
            if len(directory) > 4096 or (directory != "_internal" and not _is_internal_path(directory)):
                raise ValueError("Unsafe or unmanaged update directory")
            folded = directory.casefold()
            if folded in paths:
                raise ValueError("Duplicate update path")
            paths.add(folded)
        for path in paths:
            while "/" in path:
                path = path.rpartition("/")[0]
                if path in paths:
                    raise ValueError("File and directory names collide")

        assigned: set[int] = set()
        end = None
        for segment in self.segments:
            if end is not None and segment.offset != end:
                raise ValueError("Non-contiguous update segments")
            end = segment.offset + segment.size
            for number in segment.files:
                if not 0 <= number < len(self.files) or number in assigned:
                    raise ValueError("Invalid or repeated segment file reference")
                assigned.add(number)
        if len({base.version for base in self.baselines}) != len(self.baselines):
            raise ValueError("Duplicate update baseline")
        if any(base.segment_count > len(self.segments) for base in self.baselines):
            raise ValueError("Invalid update segment count")
        return self


class UpdateDataIndex(BaseModel):
    format: Literal[1]
    version: str = Field(pattern=STABLE_VERSION)
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    platforms: dict[str, PlatformIndex] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_offsets(self) -> UpdateDataIndex:
        # Platform ordering in a JSON object is not significant.
        groups = (p.segments for p in self.platforms.values() if p.segments)
        end = 0
        for segments in sorted(groups, key=lambda group: group[0].offset):
            if segments[0].offset != end:
                raise ValueError("Overlapping or missing platform data")
            end = segments[-1].offset + segments[-1].size
        return self


def encode_index(index: UpdateDataIndex) -> bytes:
    raw = index.model_dump_json().encode()
    if len(raw) > MAX_INDEX_UNPACKED:
        raise IncrementalErrorCode.INDEX_INVALID.error()
    data = gzip.compress(raw, compresslevel=6, mtime=0)
    if len(data) > MAX_INDEX_SIZE:
        raise IncrementalErrorCode.INDEX_INVALID.error()
    return data


def decode_index(data: bytes, manifest: UpdateManifest) -> UpdateDataIndex:
    spec = manifest.update_data
    if spec is None or not spec.supported:
        raise IncrementalErrorCode.INDEX_INVALID.error()
    if len(data) != spec.index.size or hashlib.sha256(data).hexdigest() != spec.index.sha256:
        raise IncrementalErrorCode.INDEX_CHECKSUM_MISMATCH.error()

    index: UpdateDataIndex | None = None
    try:
        decoder = zlib.decompressobj(wbits=31)
        raw = decoder.decompress(data, MAX_INDEX_UNPACKED + 1)
        if len(raw) <= MAX_INDEX_UNPACKED and decoder.eof and not decoder.unused_data:
            index = UpdateDataIndex.model_validate_json(raw, strict=True)
    except zlib.error, ValidationError:
        # Never chain the validation error: it embeds untrusted index input.
        index = None
    if index is None:
        raise IncrementalErrorCode.INDEX_INVALID.error()
    if index.version != manifest.version or index.commit != manifest.commit:
        raise IncrementalErrorCode.INDEX_RELEASE_MISMATCH.error()
    payload_size = sum(s.size for p in index.platforms.values() for s in p.segments)
    if len(data) + payload_size != spec.size:
        raise IncrementalErrorCode.INDEX_LENGTH_MISMATCH.error()
    return index
