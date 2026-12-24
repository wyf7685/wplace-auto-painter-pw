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
lazy from app.utils import subprocess_options
lazy from app.version import UNKNOWN_VERSION, get_build_info

lazy from .archive import extract_archive
lazy from .cancellation import checkpoint
lazy from .compatibility import validate_target
lazy from .errors import UpdateErrorCode
lazy from .helper import HelperBuildInfo
lazy from .model import PackageManifest, PreparedUpdate, UpdateInfo, expected_executable_name

type ProgressCallback = Callable[[int, int], None]
# Reserve space for directory entries, block rounding and the installation plan.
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
    progress(0, info.asset.size)
    partial_path = archive_path.with_suffix(f"{archive_path.suffix}.part")
    with partial_path.open("wb") as output:
        for chunk in chunks:
            checkpoint()
            downloaded += len(chunk)
            if downloaded > info.asset.size:
                raise UpdateErrorCode.DOWNLOAD_SIZE_MISMATCH.error()
            output.write(chunk)
            digest.update(chunk)
            progress(downloaded, info.asset.size)
            checkpoint()
        output.flush()
        os.fsync(output.fileno())

    if downloaded != info.asset.size:
        raise UpdateErrorCode.DOWNLOAD_SIZE_MISMATCH.error()
    if digest.hexdigest() != info.asset.sha256:
        raise UpdateErrorCode.DOWNLOAD_CHECKSUM_MISMATCH.error()
    checkpoint()
    partial_path.replace(archive_path)


class UpdateService:
    def prepare(
        self,
        info: UpdateInfo,
        chunks: Iterable[memoryview],
        progress: ProgressCallback,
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

        try:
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
        except OSError as exc:
            raise UpdateErrorCode.STAGING_FAILED.error() from exc

    @staticmethod
    def discard(prepared: PreparedUpdate) -> None:
        root = prepared.archive_path.parent
        if root.parent != UPDATES_DIR or prepared.payload_dir != root / "staging" / APP_NAME:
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
