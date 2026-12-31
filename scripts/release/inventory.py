"""Safely inventory release archives and optionally materialize package files."""

import hashlib
import stat
from contextlib import nullcontext
from itertools import chain
from pathlib import Path
from typing import Protocol
lazy import tarfile
lazy import zipfile

from app.const import APP_NAME
from app.update.container import MAX_TARGET_SIZE, FileEntry, PlatformIndex
from app.update.model import PackageManifest, is_safe_filename_segment
from app.update.release import MAX_METADATA_BYTES

READ_CHUNK_SIZE = 1024 * 1024


class _Readable(Protocol):
    def read(self, n: int = -1, /) -> bytes: ...


class _InventoryWriter:
    def __init__(self, destination: Path | None) -> None:
        self.destination = destination
        self.entries: dict[str, FileEntry] = {}
        self.package: PackageManifest | None = None
        self.seen_files: set[str] = set()
        self.seen_dirs: set[str] = set()
        self.explicit_dirs: set[str] = set()
        self.total_size = 0

    def add_directory(self, name: str) -> None:
        relative = _relative_member_path(name, directory=True)
        _validate_directory_path(relative)
        if not relative:
            return
        folded = relative.casefold()
        if folded in self.seen_files:
            raise ValueError(f"Archive directory collides with a file: {name!r}")
        parts = relative.split("/")
        for index in range(1, len(parts)):
            if "/".join(parts[:index]).casefold() in self.seen_files:
                raise ValueError(f"Archive directory collides with a file: {name!r}")
        self._remember_directories(relative)
        self.explicit_dirs.add(relative)

    def add_file(self, name: str, stream: _Readable, *, mode: int | None, declared_size: int) -> None:
        relative = FileEntry.validate_path(_relative_member_path(name, directory=False))
        folded = relative.casefold()
        if folded in self.seen_files or folded in self.seen_dirs:
            raise ValueError(f"Duplicate or colliding archive member: {name!r}")
        parts = relative.split("/")
        for index in range(1, len(parts)):
            if "/".join(parts[:index]).casefold() in self.seen_files:
                raise ValueError(f"Archive member collides with a file: {name!r}")
        if declared_size < 0 or declared_size > MAX_TARGET_SIZE:
            raise ValueError(f"Archive member exceeds the size limit: {name!r}")
        if self.total_size + declared_size > MAX_TARGET_SIZE:
            raise ValueError("Archive expands beyond the allowed size")

        manifest = None
        if relative == "package-manifest.json":
            if declared_size > MAX_METADATA_BYTES:
                raise ValueError("Package manifest exceeds the size limit")
            manifest = bytearray()
        target = None if self.destination is None else self.destination.joinpath(*parts)
        if target is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        size = 0
        with target.open("xb") if target is not None else nullcontext() as output:
            while chunk := stream.read(READ_CHUNK_SIZE):
                size += len(chunk)
                if size > declared_size or self.total_size + size > MAX_TARGET_SIZE:
                    raise ValueError(f"Archive member size mismatch: {name!r}")
                digest.update(chunk)
                if manifest is not None:
                    manifest.extend(chunk)
                if output is not None:
                    output.write(chunk)
        if size != declared_size:
            raise ValueError(f"Archive member size mismatch: {name!r}")
        if manifest is not None:
            self.package = PackageManifest.model_validate_json(manifest, strict=True)
        self.total_size += size
        self.entries[relative] = FileEntry(path=relative, size=size, sha256=digest.hexdigest(), mode=mode)
        self.seen_files.add(folded)
        if len(parts) > 1:
            self._remember_directories(relative.rpartition("/")[0])

    def _remember_directories(self, relative: str) -> None:
        parts = relative.split("/")
        for index in range(1, len(parts) + 1):
            self.seen_dirs.add("/".join(parts[:index]).casefold())

    def finish(self) -> tuple[PlatformIndex, PackageManifest]:
        if self.package is None:
            raise ValueError("Archive is missing package-manifest.json")
        # Archive members can appear in any order and omit intermediate directories.
        leaves = self.explicit_dirs.copy()
        for name in chain(self.entries, self.explicit_dirs):
            while "/" in name:
                name = name.rpartition("/")[0]
                leaves.discard(name)
        inventory = PlatformIndex(
            files=[self.entries[path] for path in sorted(self.entries)],
            empty_dirs=sorted(leaves),
            segments=[],
            baselines=[],
        )
        return inventory, self.package


def _relative_member_path(name: str, *, directory: bool) -> str:
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or ":" in name
        or "\x00" in name
        or any(ord(char) < 0x20 for char in name)
    ):
        raise ValueError(f"Unsafe archive member: {name!r}")
    trimmed = name[:-1] if directory and name.endswith("/") else name
    if not trimmed:
        raise ValueError(f"Unsafe archive member: {name!r}")
    parts = trimmed.split("/")
    if not all(is_safe_filename_segment(part) for part in parts):
        raise ValueError(f"Unsafe archive member: {name!r}")
    if parts[0] != APP_NAME:
        raise ValueError(f"Archive member is outside the package root: {name!r}")
    if len(parts) == 1:
        if not directory:
            raise ValueError(f"Archive member is outside the package root: {name!r}")
        return ""
    return "/".join(parts[1:])


def _validate_directory_path(relative: str) -> None:
    if not relative or relative == "_internal" or relative.startswith("_internal/"):
        return
    raise ValueError(f"Unmanaged archive directory: {relative!r}")


def _inventory_zip(archive: Path, destination: Path | None) -> tuple[PlatformIndex, PackageManifest]:
    writer = _InventoryWriter(destination)
    try:
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                file_type = stat.S_IFMT(info.external_attr >> 16)
                if info.is_dir():
                    if file_type not in {0, stat.S_IFDIR}:
                        raise ValueError(f"Archive contains a non-directory entry: {info.filename!r}")
                    writer.add_directory(info.filename)
                    continue
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError(f"Archive contains a symbolic link: {info.filename!r}")
                if file_type not in {0, stat.S_IFREG}:
                    raise ValueError(f"Archive contains a non-regular entry: {info.filename!r}")
                with bundle.open(info) as stream:
                    writer.add_file(info.filename, stream, mode=None, declared_size=info.file_size)
    except (zipfile.BadZipFile, RuntimeError) as exc:
        raise ValueError(f"Invalid ZIP archive: {archive.name}") from exc
    return writer.finish()


def _inventory_tar(archive: Path, destination: Path | None) -> tuple[PlatformIndex, PackageManifest]:
    writer = _InventoryWriter(destination)
    try:
        with tarfile.open(archive, mode="r:gz") as bundle:
            for member in bundle:
                if member.isdir():
                    writer.add_directory(member.name)
                    continue
                if member.issym() or member.islnk():
                    raise ValueError(f"Archive contains a link: {member.name!r}")
                if not member.isfile():
                    raise ValueError(f"Archive contains a non-regular entry: {member.name!r}")
                stream = bundle.extractfile(member)
                if stream is None:
                    raise ValueError(f"Cannot read archive member: {member.name!r}")
                with stream:
                    writer.add_file(member.name, stream, mode=member.mode & 0o777, declared_size=member.size)
    except tarfile.TarError as exc:
        raise ValueError(f"Invalid TAR archive: {archive.name}") from exc
    return writer.finish()


def inventory_archive(archive: Path, destination: Path | None) -> tuple[PlatformIndex, PackageManifest]:
    """Hash the final archive, materializing files only when building payload layers."""
    if archive.name.endswith(".zip"):
        return _inventory_zip(archive, destination)
    if archive.name.endswith(".tar.gz"):
        return _inventory_tar(archive, destination)
    raise ValueError(f"Unsupported release archive: {archive.name}")
