lazy from packaging.version import Version

lazy from app.version import BuildInfo

lazy from .errors import UpdateErrorCode
lazy from .model import ReleaseCompatibility, UpdateManifest


def select_update_target(local: Version, manifest: UpdateManifest) -> ReleaseCompatibility | None:
    if local >= Version(manifest.version):
        return None
    if manifest.accepts(local):
        return manifest
    for bridge in manifest.compatible_releases:
        if bridge.accepts(local):
            return bridge
    raise UpdateErrorCode.NO_UPGRADE_PATH.error()


def validate_target(local: BuildInfo, manifest: UpdateManifest) -> None:
    if not manifest.accepts(Version(local.version)):
        raise UpdateErrorCode.NO_UPGRADE_PATH.error()
    if manifest.updater_protocol > local.updater_protocol:
        raise UpdateErrorCode.PROTOCOL_UNSUPPORTED.error()
