"""Bounded extraction of full update archives into private staging directories."""

import os
import stat
from pathlib import Path, PurePosixPath
from typing import IO
lazy import tarfile
lazy import zipfile
lazy import zlib

from .cancellation import checkpoint
from .errors import UpdateErrorCode
from .model import is_safe_filename_segment

EXTRACT_CHUNK_SIZE = 1024 * 1024
MAX_UNPACKED_SIZE = 2 * 1024 * 1024 * 1024
MAX_EXPANSION_RATIO = 12


def _safe_member_path(root: Path, member_name: str) -> Path:
    if "\\" in member_name or ":" in member_name or "\x00" in member_name:
        raise UpdateErrorCode.ARCHIVE_INVALID.error()

    member = PurePosixPath(member_name)
    if member.is_absolute() or not member.parts or any(not is_safe_filename_segment(part) for part in member.parts):
        raise UpdateErrorCode.ARCHIVE_INVALID.error()

    resolved_root = root.resolve()
    target = root.joinpath(*member.parts).resolve()
    if not target.is_relative_to(resolved_root) or target == resolved_root:
        raise UpdateErrorCode.ARCHIVE_INVALID.error()
    return target


def _max_unpacked_bytes(archive_size: int) -> int:
    return min(MAX_UNPACKED_SIZE, archive_size * MAX_EXPANSION_RATIO)


def _validate_unpacked_size(total: int, archive_size: int) -> int:
    maximum = _max_unpacked_bytes(archive_size)
    if total > maximum:
        raise UpdateErrorCode.ARCHIVE_INVALID.error()
    return maximum


def _copy_bounded(source: IO[bytes], output: IO[bytes], *, written: int, maximum: int) -> int:
    while chunk := source.read(EXTRACT_CHUNK_SIZE):
        checkpoint()
        written += len(chunk)
        if written > maximum:
            raise UpdateErrorCode.ARCHIVE_INVALID.error()
        output.write(chunk)
    return written


def _extract_zip(archive: Path, destination: Path, archive_size: int) -> None:
    with zipfile.ZipFile(archive) as file:
        infos = file.infolist()
        maximum = _validate_unpacked_size(sum(info.file_size for info in infos), archive_size)
        written = 0
        seen_files: set[str] = set()
        for info in infos:
            checkpoint()
            target = _safe_member_path(destination, info.filename)
            mode = info.external_attr >> 16
            file_type = stat.S_IFMT(mode)
            if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
                raise UpdateErrorCode.ARCHIVE_INVALID.error()
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue

            folded = str(target).casefold()
            if folded in seen_files:
                raise UpdateErrorCode.ARCHIVE_INVALID.error()
            seen_files.add(folded)

            target.parent.mkdir(parents=True, exist_ok=True)
            with file.open(info) as source, target.open("wb") as output:
                written = _copy_bounded(source, output, written=written, maximum=maximum)
            if mode and os.name != "nt":
                target.chmod(mode & 0o777)


def _extract_tar(archive: Path, destination: Path, archive_size: int) -> None:
    with tarfile.open(archive, "r:gz") as file:
        # Avoid a non-cancellable pass over the entire compressed stream before extraction.
        maximum = _max_unpacked_bytes(archive_size)
        declared = written = 0
        seen_files: set[str] = set()
        for member in file:
            checkpoint()
            declared += member.size
            if declared > maximum:
                raise UpdateErrorCode.ARCHIVE_INVALID.error()
            target = _safe_member_path(destination, member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise UpdateErrorCode.ARCHIVE_INVALID.error()

            folded = str(target).casefold()
            if folded in seen_files:
                raise UpdateErrorCode.ARCHIVE_INVALID.error()
            seen_files.add(folded)

            source = file.extractfile(member)
            if source is None:
                raise UpdateErrorCode.ARCHIVE_INVALID.error()
            target.parent.mkdir(parents=True, exist_ok=True)
            with source, target.open("wb") as output:
                written = _copy_bounded(source, output, written=written, maximum=maximum)
            if os.name != "nt":
                target.chmod(member.mode & 0o777)


def extract_archive(archive: Path, destination: Path, archive_size: int) -> None:
    try:
        if archive.name.endswith(".zip"):
            _extract_zip(archive, destination, archive_size)
        elif archive.name.endswith(".tar.gz"):
            _extract_tar(archive, destination, archive_size)
        else:
            raise UpdateErrorCode.ARCHIVE_INVALID.error()
    except (
        zipfile.BadZipFile,
        tarfile.TarError,
        EOFError,
        zlib.error,
        RuntimeError,
        FileExistsError,
        NotADirectoryError,
    ):
        raise UpdateErrorCode.ARCHIVE_INVALID.error() from None
