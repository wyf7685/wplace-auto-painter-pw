import contextlib
import hashlib
import os
import uuid
from collections.abc import Callable, Generator, Iterable
from pathlib import Path
lazy import shutil
lazy import subprocess
lazy import tempfile

lazy from packaging.version import Version

lazy from app.config import migration_complete, write_document
lazy from app.const import APP_NAME, INSTALL_DIR, IS_FROZEN, PACKAGE_MANIFEST_FILE, UPDATES_DIR, assets
lazy from app.log import logger
lazy from app.utils import subprocess_options
lazy from app.version import UNKNOWN_VERSION, get_build_info

lazy from .archive import extract_archive
lazy from .cancellation import checkpoint
lazy from .compatibility import validate_target
lazy from .container import decode_index
lazy from .errors import IncrementalError, IncrementalErrorCode, UpdateError, UpdateErrorCode, safe_update_exception
lazy from .helper import HelperBuildInfo
lazy from .incremental import apply_plan, select_plan, validate_managed_entries
lazy from .model import (
    DownloadPhase,
    PackageManifest,
    PreparedUpdate,
    UpdateDataSpec,
    UpdateInfo,
    current_platform_key,
    expected_executable_name,
)

type ProgressCallback = Callable[[DownloadPhase, int, int], None]
type RangeFetcher = Callable[[str, int, int, int], Iterable[memoryview]]
# Allow one allocation unit per file plus directory and plan metadata.
FILE_ALLOCATION_SLACK = 4096
STAGING_METADATA_RESERVE = 8 * 1024 * 1024


@contextlib.contextmanager
def _staging_root(version: str) -> Generator[Path]:
    """Own the new tree until a prepared update is handed to the caller."""
    checkpoint()
    root = UPDATES_DIR / f"{version}-{uuid.uuid4().hex}"
    root.mkdir()
    try:
        (root / "staging").mkdir()
        yield root
        checkpoint()
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise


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


def _download_archive(
    info: UpdateInfo, chunks: Iterable[memoryview], progress: ProgressCallback, archive_path: Path
) -> None:
    digest = hashlib.sha256()
    downloaded = 0
    progress(DownloadPhase.FULL, 0, info.asset.size)
    partial_path = archive_path.with_suffix(f"{archive_path.suffix}.part")
    with partial_path.open("wb") as output:
        for chunk in chunks:
            checkpoint()
            downloaded += len(chunk)
            if downloaded > info.asset.size:
                raise UpdateErrorCode.DOWNLOAD_SIZE_MISMATCH.error()
            output.write(chunk)
            digest.update(chunk)
            progress(DownloadPhase.FULL, downloaded, info.asset.size)
            checkpoint()
        output.flush()
        os.fsync(output.fileno())

    if downloaded != info.asset.size:
        raise UpdateErrorCode.DOWNLOAD_SIZE_MISMATCH.error()
    if digest.hexdigest() != info.asset.sha256:
        raise UpdateErrorCode.DOWNLOAD_CHECKSUM_MISMATCH.error()
    checkpoint()
    partial_path.replace(archive_path)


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
        log.opt(exception=safe_update_exception(error)).warning(message, error.code, target)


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
        try:
            helper_size = assets.update_helper.stat().st_size
        except FileNotFoundError:
            raise UpdateErrorCode.HELPER_MISSING.error() from None
        except OSError as exc:
            raise UpdateErrorCode.HELPER_INVALID.error() from exc

        data = info.manifest.update_data
        try:
            if info.update_data_url is not None and fetch_range is not None and data is not None and data.supported:
                try:
                    return self._prepare_incremental(
                        info, data, info.update_data_url, progress, fetch_range, helper_size
                    )
                except IncrementalError as exc:
                    checkpoint()
                    _report_fallback(exc, info.manifest.version)
            else:
                logger.debug(
                    "Using full update; code={code}, target={target}",
                    code=IncrementalErrorCode.DATA_UNAVAILABLE.value,
                    target=info.manifest.version,
                )
            return self._prepare_full(info, chunks, progress, helper_size)
        except OSError as exc:
            raise UpdateErrorCode.STAGING_FAILED.error() from exc

    def _prepare_incremental(
        self,
        info: UpdateInfo,
        data: UpdateDataSpec,
        url: str,
        progress: ProgressCallback,
        fetch_range: RangeFetcher,
        helper_size: int,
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
        for chunk in _iter_range(fetch_range, url, 0, data.index.size, data.size, DownloadPhase.INDEX, progress):
            index_buffer.extend(chunk)
        index = decode_index(bytes(index_buffer), info.manifest)
        plan = select_plan(index, platform_key, local.version, local.commit)
        overhead = (
            len(plan.platform.files) + len(plan.platform.empty_dirs)
        ) * FILE_ALLOCATION_SLACK + STAGING_METADATA_RESERVE
        _check_space(plan.target_size + helper_size + overhead)

        with _staging_root(info.manifest.version) as update_root:
            payload_dir = update_root / "staging" / APP_NAME
            payload_dir.mkdir()
            stream = _iter_range(
                fetch_range,
                url,
                data.index.size + plan.payload_offset,
                plan.payload_size,
                data.size,
                DownloadPhase.PAYLOAD,
                progress,
            )
            with contextlib.closing(stream):
                apply_plan(plan, local_root=INSTALL_DIR, payload_dir=payload_dir, payload=stream)
            try:
                package_manifest = load_package_manifest(payload_dir / "package-manifest.json")
                validate_managed_entries(plan.platform, package_manifest)
                self._validate_package(info, payload_dir, package_manifest)
            except UpdateError as exc:
                raise IncrementalErrorCode.PACKAGE_MISMATCH.error() from exc
            return PreparedUpdate(info, None, payload_dir, package_manifest)

    def _prepare_full(
        self,
        info: UpdateInfo,
        chunks: Iterable[memoryview],
        progress: ProgressCallback,
        helper_size: int,
    ) -> PreparedUpdate:
        # Budget the archive plus four times its size for the extracted application.
        _check_space(info.asset.size * 5 + helper_size + STAGING_METADATA_RESERVE)
        with _staging_root(info.manifest.version) as root:
            archive = root / info.asset.name
            _download_archive(info, chunks, progress, archive)
            staging = root / "staging"
            extract_archive(archive, staging, info.asset.size)
            payload = staging / APP_NAME
            package = load_package_manifest(payload / "package-manifest.json")
            self._validate_package(info, payload, package)
            return PreparedUpdate(info, archive, payload, package)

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
        try:
            expected = HelperBuildInfo.model_validate_json(assets.build_info.read_bytes()).update_helper
        except OSError, ValueError:
            raise UpdateErrorCode.HELPER_INVALID.error() from None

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
        try:
            shutil.copyfile(assets.update_helper, helper_path)
            # Verify the exact copy we will execute against this installation, not the target.
            with helper_path.open("rb") as stream:
                if (
                    os.fstat(stream.fileno()).st_size != expected.size
                    or hashlib.file_digest(stream, "sha256").hexdigest() != expected.sha256
                ):
                    raise UpdateErrorCode.HELPER_INVALID.error()
            if os.name != "nt":
                helper_path.chmod(0o755)
            write_document(plan_file, plan)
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
