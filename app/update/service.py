import contextlib
import hashlib
import os
import stat
import uuid
from collections.abc import Callable, Generator, Iterable
from pathlib import Path, PurePosixPath
from typing import IO
lazy import shutil
lazy import subprocess
lazy import tarfile
lazy import tempfile
lazy import zipfile
lazy import zlib

lazy from packaging.version import Version

lazy from app.config import migration_complete, write_document
lazy from app.const import APP_NAME, INSTALL_DIR, IS_FROZEN, PACKAGE_MANIFEST_FILE, UPDATES_DIR, assets
lazy from app.log import logger
lazy from app.utils import subprocess_options
lazy from app.version import UNKNOWN_VERSION, get_build_info

lazy from .cancellation import checkpoint
lazy from .compatibility import validate_target
lazy from .container import decode_index
lazy from .errors import IncrementalError, IncrementalErrorCode, UpdateError, UpdateErrorCode
lazy from .incremental import apply_plan, select_plan, validate_managed_entries
lazy from .model import (
    DownloadPhase,
    PackageManifest,
    PreparedUpdate,
    UpdateDataSpec,
    UpdateInfo,
    current_platform_key,
    expected_executable_name,
    is_safe_filename_segment,
)

type ProgressCallback = Callable[[DownloadPhase, int, int], None]
type RangeFetcher = Callable[[str, int, int, int], Iterable[memoryview]]
EXTRACT_CHUNK_SIZE = 1024 * 1024
MAX_UNPACKED_SIZE = 2 * 1024 * 1024 * 1024
MAX_EXPANSION_RATIO = 12
# Allow one allocation unit per file plus directory and plan metadata.
FILE_ALLOCATION_SLACK = 4096
STAGING_METADATA_RESERVE = 1024 * 1024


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


def _extract_archive(archive: Path, destination: Path, archive_size: int) -> None:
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


def load_package_manifest(path: Path) -> PackageManifest:
    try:
        return PackageManifest.model_validate_json(path.read_bytes())
    except OSError, ValueError:
        raise UpdateErrorCode.PACKAGE_INVALID.error() from None


def _check_space(required: int) -> None:
    UPDATES_DIR.mkdir(parents=True, exist_ok=True)
    available = shutil.disk_usage(UPDATES_DIR).free
    if available < required:
        raise UpdateErrorCode.INSUFFICIENT_SPACE.error(required=required, available=available)


def _iter_range(
    fetch_range: RangeFetcher,
    url: str,
    offset: int,
    length: int,
    total: int,
    phase: DownloadPhase,
    progress: ProgressCallback,
) -> Generator[memoryview]:
    checkpoint()
    if not length:
        return
    progress(phase, 0, length)
    received = 0
    try:
        iterator = iter(fetch_range(url, offset, length, total))
    except (OSError, UpdateError) as exc:
        raise IncrementalErrorCode.RANGE_FAILED.error() from exc
    try:
        while True:
            checkpoint()
            try:
                chunk = next(iterator)
            except StopIteration:
                break
            except (OSError, UpdateError) as exc:
                raise IncrementalErrorCode.RANGE_FAILED.error() from exc
            if not chunk:
                continue
            received += len(chunk)
            if received > length:
                raise IncrementalErrorCode.RANGE_INVALID.error()
            progress(phase, received, length)
            checkpoint()
            yield chunk
        if received != length:
            raise IncrementalErrorCode.RANGE_INVALID.error()
    finally:
        if isinstance(iterator, Generator):
            iterator.close()


def _report_fallback(error: IncrementalError, target: str) -> None:
    log = logger.bind(code=error.code.value, target=target, fallback="full")
    message = "Incremental update unavailable; code={}, target={}, fallback=full"
    if error.code in {IncrementalErrorCode.BASELINE_UNAVAILABLE, IncrementalErrorCode.DATA_UNAVAILABLE}:
        log.debug(message, error.code, target)
    elif error.code in {
        IncrementalErrorCode.RANGE_UNSUPPORTED,
        IncrementalErrorCode.SOURCE_CHANGED,
        IncrementalErrorCode.SOURCE_MISSING,
    }:
        log.info(message, error.code, target)
    else:
        # Keep frames, not arbitrary transport messages or validation inputs.
        safe = error.code.error().with_traceback(error.__traceback__)
        cause = error.__cause__
        if isinstance(cause, UpdateError):
            safe.__cause__ = cause.code.error(**cause.context).with_traceback(cause.__traceback__)
        log.opt(exception=safe).warning(message, error.code, target)


class UpdateService:
    def prepare(
        self,
        info: UpdateInfo,
        chunks: Iterable[memoryview],
        progress: ProgressCallback,
        *,
        fetch_range: RangeFetcher | None = None,
    ) -> PreparedUpdate:
        if not IS_FROZEN:
            raise UpdateErrorCode.LOCAL_BUILD_UNAVAILABLE.error()

        checkpoint()
        data = info.manifest.update_data
        try:
            if info.update_data_url is not None and fetch_range is not None and data is not None and data.supported:
                try:
                    return self._prepare_incremental(info, data, info.update_data_url, progress, fetch_range)
                except IncrementalError as exc:
                    checkpoint()
                    _report_fallback(exc, info.manifest.version)
            else:
                logger.debug(
                    "Using full update; code={code}, target={target}",
                    code=IncrementalErrorCode.DATA_UNAVAILABLE.value,
                    target=info.manifest.version,
                )
            return self._prepare_full(info, chunks, progress)
        except OSError as exc:
            raise UpdateErrorCode.STAGING_FAILED.error() from exc

    def _prepare_incremental(
        self,
        info: UpdateInfo,
        data: UpdateDataSpec,
        url: str,
        progress: ProgressCallback,
        fetch_range: RangeFetcher,
    ) -> PreparedUpdate:
        local = get_build_info()
        if (
            local is None
            or local.version == UNKNOWN_VERSION
            or not local.commit
            or len(local.commit) != 40
            or any(char not in "0123456789abcdef" for char in local.commit)
        ):
            raise IncrementalErrorCode.BASELINE_UNAVAILABLE.error()
        try:
            platform_key = current_platform_key()
        except UpdateError as exc:
            raise IncrementalErrorCode.DATA_UNAVAILABLE.error() from exc

        index_buffer = bytearray()
        for chunk in _iter_range(fetch_range, url, 0, data.index.size, data.size, "index", progress):
            index_buffer.extend(chunk)
        index = decode_index(bytes(index_buffer), info.manifest)
        plan = select_plan(index, platform_key, local.version, local.commit)
        try:
            helper_size = assets.update_helper.stat().st_size
        except FileNotFoundError:
            raise UpdateErrorCode.HELPER_MISSING.error() from None
        overhead = len(plan.platform.files) * FILE_ALLOCATION_SLACK + STAGING_METADATA_RESERVE
        _check_space(plan.target_size + helper_size + overhead)

        update_root = UPDATES_DIR / f"{info.manifest.version}-{uuid.uuid4().hex}"
        staging_root = update_root / "staging"
        payload_dir = staging_root / APP_NAME
        try:
            checkpoint()
            update_root.mkdir(parents=True)
            staging_root.mkdir()
            payload_dir.mkdir(parents=True)
            stream = _iter_range(
                fetch_range,
                url,
                data.index.size + plan.payload_offset,
                plan.payload_size,
                data.size,
                "payload",
                progress,
            )
            with contextlib.closing(stream):
                apply_plan(plan, local_root=INSTALL_DIR, payload_dir=payload_dir, payload=stream)
            try:
                package_manifest = load_package_manifest(payload_dir / "package-manifest.json")
                validate_managed_entries(plan.platform.files, package_manifest)
                self._validate_package(info, payload_dir, package_manifest)
            except UpdateError as exc:
                raise IncrementalErrorCode.PACKAGE_MISMATCH.error() from exc
            checkpoint()
            return PreparedUpdate(info, None, payload_dir, package_manifest)
        except BaseException:
            shutil.rmtree(update_root, ignore_errors=True)
            raise

    def _prepare_full(
        self,
        info: UpdateInfo,
        chunks: Iterable[memoryview],
        progress: ProgressCallback,
    ) -> PreparedUpdate:
        _check_space(info.asset.size * 5)

        update_root = UPDATES_DIR / f"{info.manifest.version}-{uuid.uuid4().hex}"
        archive_path = update_root / info.asset.name
        staging_root = update_root / "staging"
        digest = hashlib.sha256()
        downloaded = 0
        try:
            checkpoint()
            update_root.mkdir(parents=True)
            progress("full", 0, info.asset.size)
            partial_path = archive_path.with_suffix(f"{archive_path.suffix}.part")
            with partial_path.open("wb") as output:
                for chunk in chunks:
                    checkpoint()
                    downloaded += len(chunk)
                    if downloaded > info.asset.size:
                        raise UpdateErrorCode.DOWNLOAD_SIZE_MISMATCH.error()
                    output.write(chunk)
                    digest.update(chunk)
                    progress("full", downloaded, info.asset.size)
                    checkpoint()
                output.flush()
                os.fsync(output.fileno())

            if downloaded != info.asset.size:
                raise UpdateErrorCode.DOWNLOAD_SIZE_MISMATCH.error()
            if digest.hexdigest() != info.asset.sha256:
                raise UpdateErrorCode.DOWNLOAD_CHECKSUM_MISMATCH.error()
            checkpoint()
            partial_path.replace(archive_path)

            staging_root.mkdir()
            _extract_archive(archive_path, staging_root, info.asset.size)
            payload_dir = staging_root / APP_NAME
            package_manifest = load_package_manifest(payload_dir / "package-manifest.json")
            self._validate_package(info, payload_dir, package_manifest)
            checkpoint()
        except BaseException:
            shutil.rmtree(update_root, ignore_errors=True)
            raise

        return PreparedUpdate(info, archive_path, payload_dir, package_manifest)

    @staticmethod
    def discard(prepared: PreparedUpdate) -> None:
        root = prepared.payload_dir.parent.parent
        if root.parent != UPDATES_DIR or prepared.payload_dir != root / "staging" / APP_NAME:
            return
        if prepared.archive_path is not None and prepared.archive_path.parent != root:
            return
        if (root / "backup").exists() or (root / "update-plan.json").exists():
            return
        shutil.rmtree(root, ignore_errors=True)

    @staticmethod
    def _validate_package(info: UpdateInfo, payload_dir: Path, package: PackageManifest) -> None:
        if (
            package.version != info.manifest.version
            or package.tag != info.manifest.tag
            or package.commit != info.manifest.commit
            or package.updater_protocol != info.manifest.updater_protocol
            or package.executable != expected_executable_name()
            or any(not (payload_dir / entry).exists() for entry in package.managed_entries)
        ):
            raise UpdateErrorCode.PACKAGE_INVALID.error()

    def launch_helper(self, prepared: PreparedUpdate) -> subprocess.Popen[bytes]:
        if not IS_FROZEN:
            raise UpdateErrorCode.LOCAL_BUILD_UNAVAILABLE.error()
        local = get_build_info()
        if local is None or local.version == UNKNOWN_VERSION:
            raise UpdateErrorCode.LOCAL_BUILD_UNAVAILABLE.error()
        target = prepared.info.manifest
        validate_target(local, target)
        # v0.3.x can repair incomplete migrations; later releases drop both importers.
        if Version(target.version) >= Version("0.4.0") and not migration_complete():
            raise UpdateErrorCode.MIGRATION_PENDING.error()
        if not assets.update_helper.is_file():
            raise UpdateErrorCode.HELPER_MISSING.error()

        current_package = load_package_manifest(PACKAGE_MANIFEST_FILE)
        self._check_install_writable()
        # Once handoff starts, the helper must acquire ownership without interruption.
        checkpoint()

        try:
            return self._start_helper(prepared, current_package)
        except OSError as exc:
            raise UpdateErrorCode.HELPER_FAILED.error() from exc

    @staticmethod
    def _start_helper(prepared: PreparedUpdate, current_package: PackageManifest) -> subprocess.Popen[bytes]:
        update_root = prepared.payload_dir.parent.parent
        helper_suffix = ".exe" if os.name == "nt" else ""
        helper_path = UPDATES_DIR / f"helper-{uuid.uuid4().hex}{helper_suffix}"
        shutil.copy2(assets.update_helper, helper_path)
        if os.name != "nt":
            helper_path.chmod(0o755)

        ready_file = update_root / "ready"
        plan_file = update_root / "update-plan.json"
        backup_dir = update_root / "backup"
        log_file = UPDATES_DIR / "updater.log"
        plan = {
            "schema_version": 1,
            "parent_pid": os.getpid(),
            "install_dir": str(INSTALL_DIR),
            "staging_dir": str(prepared.payload_dir),
            "backup_dir": str(backup_dir),
            "executable": prepared.package_manifest.executable,
            "ready_file": str(ready_file),
            "log_file": str(log_file),
            "old_managed_entries": current_package.managed_entries,
            "new_managed_entries": prepared.package_manifest.managed_entries,
            "readiness_timeout": 45.0,
        }
        write_document(plan_file, plan)

        try:
            return subprocess.Popen(  # noqa: S603
                [str(helper_path), str(plan_file)],
                cwd=INSTALL_DIR,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **subprocess_options(),
            )
        except Exception:
            plan_file.unlink(missing_ok=True)
            helper_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _check_install_writable() -> None:
        try:
            with tempfile.NamedTemporaryFile(dir=INSTALL_DIR, prefix=".update-write-test-", delete=True):
                pass
        except OSError as exc:
            raise UpdateErrorCode.INSTALL_NOT_WRITABLE.error() from exc

    @staticmethod
    def cleanup_old_helpers() -> None:
        if not UPDATES_DIR.is_dir():
            return
        for path in UPDATES_DIR.glob("helper-*"):
            try:
                path.unlink()
            except OSError:
                continue
