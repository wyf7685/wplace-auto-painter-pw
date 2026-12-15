lazy from packaging.version import Version

lazy from app.version import BuildInfo

lazy from .model import ReleaseCompatibility, UpdateManifest, UpdatePathError, UpdateProtocolError


def select_update_target(local: Version, manifest: UpdateManifest) -> ReleaseCompatibility | None:
    if local >= Version(manifest.version):
        return None
    if manifest.accepts(local):
        return manifest
    for bridge in manifest.compatible_releases:
        if bridge.accepts(local):
            return bridge
    raise UpdatePathError(f"No upgrade path from {local} to {manifest.version}")


def validate_target(local: BuildInfo, manifest: UpdateManifest) -> None:
    if not manifest.accepts(Version(local.version)):
        raise UpdatePathError(f"Cannot upgrade directly from {local.version} to {manifest.version}")
    if manifest.updater_protocol > local.updater_protocol:
        raise UpdateProtocolError(
            f"Release requires updater protocol {manifest.updater_protocol}; local protocol is {local.updater_protocol}"
        )
