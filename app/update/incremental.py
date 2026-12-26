import hashlib
import os
import stat
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
lazy import zlib

from app.const import APP_NAME

from .cancellation import checkpoint
from .container import FileEntry, PlatformIndex, Segment, UpdateDataIndex
from .errors import IncrementalErrorCode
from .model import PackageManifest

CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class IncrementalPlan:
    platform: PlatformIndex
    segments: list[Segment]

    @property
    def payload_offset(self) -> int:
        return self.segments[0].offset if self.segments else 0

    @property
    def payload_size(self) -> int:
        return sum(segment.size for segment in self.segments)

    @property
    def target_size(self) -> int:
        return sum(entry.size for entry in self.platform.files)


def validate_managed_entries(platform: PlatformIndex, package_manifest: PackageManifest) -> None:
    roots = {entry.path.partition("/")[0] for entry in platform.files}
    roots.update(path.partition("/")[0] for path in platform.empty_dirs)
    if roots != set(package_manifest.managed_entries):
        raise IncrementalErrorCode.PACKAGE_MISMATCH.error()


def select_plan(index: UpdateDataIndex, platform_key: str, version: str, commit: str) -> IncrementalPlan:
    platform = index.platforms.get(platform_key)
    if platform is None:
        raise IncrementalErrorCode.BASELINE_UNAVAILABLE.error()
    for base in platform.baselines:
        if base.version != version or base.commit != commit:
            continue
        if platform_key.startswith("linux-"):
            # Staging creates a new file even when reusing the installed executable's bytes.
            mode = next((entry.mode for entry in platform.files if entry.path == APP_NAME), None)
            if mode is None or not mode & stat.S_IXUSR:
                raise IncrementalErrorCode.PACKAGE_MISMATCH.error()
        return IncrementalPlan(platform, platform.segments[: base.segment_count])
    raise IncrementalErrorCode.BASELINE_UNAVAILABLE.error()


def _is_link(info: os.stat_result) -> bool:
    # On Windows junctions and other name-surrogate reparse points can redirect reads too.
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _local_chunks(root: Path, entry: FileEntry) -> Iterator[memoryview]:
    try:
        source = root
        for part in entry.path.split("/"):
            info = source.lstat()
            if _is_link(info) or not stat.S_ISDIR(info.st_mode):
                raise IncrementalErrorCode.SOURCE_UNSAFE.error()
            source /= part
        info = source.lstat()
        if _is_link(info) or not stat.S_ISREG(info.st_mode):
            raise IncrementalErrorCode.SOURCE_UNSAFE.error()
        if info.st_size != entry.size:
            raise IncrementalErrorCode.SOURCE_CHANGED.error()
        with source.open("rb") as stream:
            while block := stream.read(CHUNK_SIZE):
                yield memoryview(block)
    except FileNotFoundError:
        raise IncrementalErrorCode.SOURCE_MISSING.error() from None
    except OSError:
        raise IncrementalErrorCode.SOURCE_UNREADABLE.error() from None


def _stage_file(
    root: Path,
    entry: FileEntry,
    chunks: Iterable[memoryview],
    *,
    mismatch: IncrementalErrorCode,
) -> None:
    checkpoint()
    # FileEntry validates every component and PlatformIndex rejects conflicting paths.
    target = root / entry.path
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    written = 0
    with target.open("xb") as output:
        for chunk in chunks:
            checkpoint()
            written += len(chunk)
            if written > entry.size:
                raise mismatch.error()
            digest.update(chunk)
            output.write(chunk)
    if written != entry.size or digest.hexdigest() != entry.sha256:
        raise mismatch.error()
    if entry.mode is not None and os.name != "nt":
        target.chmod(entry.mode)


class _Chunks:
    """Split a borrowed byte stream at exact segment or file boundaries without copying."""

    def __init__(self, chunks: Iterable[memoryview]) -> None:
        self._chunks = iter(chunks)
        self._rest = memoryview(b"")

    def take(self, remaining: int) -> Iterator[memoryview]:
        while remaining:
            if not self._rest:
                try:
                    self._rest = next(self._chunks)
                except StopIteration:
                    raise IncrementalErrorCode.SEGMENT_INVALID.error() from None
            count = min(remaining, len(self._rest))
            yield self._rest[:count]
            self._rest = self._rest[count:]
            remaining -= count

    def finish(self) -> None:
        # Resume the producer after its final yield so it checks the gzip trailer and digest.
        if self._rest or next(self._chunks, None) is not None:
            raise IncrementalErrorCode.SEGMENT_INVALID.error()


def _inflate(compressed: _Chunks, segment: Segment, remaining: int) -> Iterator[memoryview]:
    digest = hashlib.sha256()
    decoder = zlib.decompressobj(wbits=31)
    for block in compressed.take(segment.size):
        digest.update(block)
        pending: bytes | memoryview = block
        while pending:
            checkpoint()
            try:
                output = decoder.decompress(pending, min(CHUNK_SIZE, remaining + 1))
            except zlib.error:
                raise IncrementalErrorCode.SEGMENT_INVALID.error() from None
            if decoder.unused_data or len(output) > remaining:
                raise IncrementalErrorCode.SEGMENT_INVALID.error()
            if output:
                remaining -= len(output)
                yield memoryview(output)
            pending = decoder.unconsumed_tail
    if remaining or not decoder.eof or digest.hexdigest() != segment.sha256:
        raise IncrementalErrorCode.SEGMENT_INVALID.error()


def apply_plan(
    plan: IncrementalPlan,
    *,
    local_root: Path,
    payload_dir: Path,
    payload: Iterable[memoryview],
) -> None:
    for directory in plan.platform.empty_dirs:
        checkpoint()
        (payload_dir / directory).mkdir(parents=True)
    files = plan.platform.files
    downloaded = {i for segment in plan.segments for i in segment.files}
    for i, entry in enumerate(files):
        if i not in downloaded:
            _stage_file(
                payload_dir,
                entry,
                _local_chunks(local_root, entry),
                mismatch=IncrementalErrorCode.SOURCE_CHANGED,
            )

    # Each file is produced exactly once in a new, private staging tree. No data is
    # activated until every segment, file and the package manifest has been verified.
    compressed = _Chunks(payload)
    for segment in plan.segments:
        total = sum(files[i].size for i in segment.files)
        decoded = _Chunks(_inflate(compressed, segment, total))
        for i in segment.files:
            _stage_file(
                payload_dir,
                files[i],
                decoded.take(files[i].size),
                mismatch=IncrementalErrorCode.FILE_CHECKSUM_MISMATCH,
            )
        decoded.finish()
    compressed.finish()
    checkpoint()
