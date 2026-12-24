from enum import StrEnum
from typing import LiteralString


class UpdateErrorCode(StrEnum):
    LOCAL_BUILD_UNAVAILABLE = "local_build_unavailable"
    PLATFORM_UNSUPPORTED = "platform_unsupported"
    NO_UPGRADE_PATH = "no_upgrade_path"
    PROTOCOL_UNSUPPORTED = "protocol_unsupported"
    MIGRATION_PENDING = "migration_pending"
    NETWORK_FAILED = "network_failed"
    HTTP_STATUS = "http_status"
    INVALID_URL = "invalid_url"
    INVALID_MANIFEST = "invalid_manifest"
    ASSET_MISSING = "asset_missing"
    INSUFFICIENT_SPACE = "insufficient_space"
    DOWNLOAD_SIZE_MISMATCH = "download_size_mismatch"
    DOWNLOAD_CHECKSUM_MISMATCH = "download_checksum_mismatch"
    ARCHIVE_INVALID = "archive_invalid"
    PACKAGE_INVALID = "package_invalid"
    STAGING_FAILED = "staging_failed"
    INSTALL_NOT_WRITABLE = "install_not_writable"
    HELPER_MISSING = "helper_missing"
    HELPER_INVALID = "helper_invalid"
    HELPER_FAILED = "helper_failed"
    UNEXPECTED = "unexpected"

    def error(self, **context: int) -> UpdateError:
        """Only public numeric arguments may cross the UI and logging boundary."""
        return UpdateError(self, context)


class UpdateError(Exception):
    """A terminal update failure with safe arguments for localization."""

    def __init__(self, code: UpdateErrorCode, context: dict[str, int]) -> None:
        # Queued log sinks reconstruct exceptions from their positional arguments.
        super().__init__(code, context)
        self.code = code
        self.context = context

    def __str__(self) -> str:
        return _MESSAGES[self.code].format_map(self.context)


def _diagnostic(exc: BaseException) -> Exception:
    if isinstance(exc, UpdateError):
        return exc.code.error(**exc.context)
    # Arbitrary exception messages can contain paths, signed URLs or validation input.
    detail = type(exc).__name__
    if isinstance(exc, OSError):
        for field in ("errno", "winerror"):
            value = getattr(exc, field, None)
            if type(value) is int:
                detail += f" {field}={value}"
    return RuntimeError(detail)


def safe_update_exception(exc: Exception) -> Exception:
    """Preserve failure frames and the explicit cause without rendering raw input."""
    safe = _diagnostic(exc).with_traceback(exc.__traceback__)
    if (cause := exc.__cause__) is not None:
        safe.__cause__ = _diagnostic(cause).with_traceback(cause.__traceback__)
    return safe


_MESSAGES: dict[UpdateErrorCode, LiteralString] = {
    UpdateErrorCode.LOCAL_BUILD_UNAVAILABLE: "Local build metadata is unavailable",
    UpdateErrorCode.PLATFORM_UNSUPPORTED: "Unsupported update platform or architecture",
    UpdateErrorCode.NO_UPGRADE_PATH: "No supported upgrade path from this version",
    UpdateErrorCode.PROTOCOL_UNSUPPORTED: "Release requires a newer updater protocol",
    UpdateErrorCode.MIGRATION_PENDING: "Configuration migration is incomplete",
    UpdateErrorCode.NETWORK_FAILED: "Update request failed",
    UpdateErrorCode.HTTP_STATUS: "Unexpected update HTTP status: {status}",
    UpdateErrorCode.INVALID_URL: "Invalid or untrusted update URL",
    UpdateErrorCode.INVALID_MANIFEST: "Invalid release metadata or update manifest",
    UpdateErrorCode.ASSET_MISSING: "Release asset is missing",
    UpdateErrorCode.INSUFFICIENT_SPACE: "Insufficient disk space: required={required}, available={available}",
    UpdateErrorCode.DOWNLOAD_SIZE_MISMATCH: "Downloaded update size mismatch",
    UpdateErrorCode.DOWNLOAD_CHECKSUM_MISMATCH: "Downloaded update checksum mismatch",
    UpdateErrorCode.ARCHIVE_INVALID: "Invalid or unsafe update archive",
    UpdateErrorCode.PACKAGE_INVALID: "Invalid update package or package manifest",
    UpdateErrorCode.STAGING_FAILED: "Cannot stage update files",
    UpdateErrorCode.INSTALL_NOT_WRITABLE: "Application directory is not writable",
    UpdateErrorCode.HELPER_MISSING: "Update helper is missing",
    UpdateErrorCode.HELPER_INVALID: "Update helper integrity check failed",
    UpdateErrorCode.HELPER_FAILED: "Cannot start update helper",
    UpdateErrorCode.UNEXPECTED: "Unexpected update failure",
}


class IncrementalErrorCode(StrEnum):
    INDEX_INVALID = "index_invalid"
    INDEX_CHECKSUM_MISMATCH = "index_checksum_mismatch"
    INDEX_RELEASE_MISMATCH = "index_release_mismatch"
    INDEX_LENGTH_MISMATCH = "index_length_mismatch"

    def error(self) -> IncrementalError:
        return IncrementalError(self)


class IncrementalError(Exception):
    """An optional update index failed validation."""

    def __init__(self, code: IncrementalErrorCode) -> None:
        super().__init__(code)
        self.code = code

    def __str__(self) -> str:
        return _INCREMENTAL_MESSAGES[self.code]


_INCREMENTAL_MESSAGES: dict[IncrementalErrorCode, LiteralString] = {
    IncrementalErrorCode.INDEX_INVALID: "Invalid update index",
    IncrementalErrorCode.INDEX_CHECKSUM_MISMATCH: "Update index checksum mismatch",
    IncrementalErrorCode.INDEX_RELEASE_MISMATCH: "Update index does not match release",
    IncrementalErrorCode.INDEX_LENGTH_MISMATCH: "Update data length mismatch",
}
