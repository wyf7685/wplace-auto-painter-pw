"""Select upgrade bridge releases for incremental update compatibility."""

import sys
lazy import subprocess

lazy from packaging.version import Version

from app.update.model import ReleaseCompatibility

from . import declaration, git, history
from .declaration import UpdateDeclaration


def bridge_available(candidate: UpdateDeclaration) -> bool:
    return history.read_eligible_release(f"v{candidate.version}", candidate) is not None


def compatible_releases(current: UpdateDeclaration) -> list[ReleaseCompatibility]:
    minimum = Version(current.min_upgrade_version)
    if minimum <= declaration.BASELINE:
        return []

    versions = git.merged_release_versions(current.version)
    target = Version(current.version)
    bridges: list[ReleaseCompatibility] = []
    for version in versions:
        if version < minimum:
            break
        if version >= target:
            continue
        tag = f"v{version}"
        try:
            candidate = declaration.parse_declaration(git.read_tag_pyproject(tag))
        except (TypeError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"Skipping unusable declaration for {tag}: {exc}", file=sys.stderr)
            continue
        if candidate is None or candidate.version != str(version) or Version(candidate.min_upgrade_version) >= minimum:
            continue
        if not bridge_available(candidate):
            print(f"Skipping unavailable bridge {tag}", file=sys.stderr)
            continue
        bridges.append(
            ReleaseCompatibility(version=candidate.version, min_upgrade_version=candidate.min_upgrade_version)
        )
        minimum = Version(candidate.min_upgrade_version)
        if minimum <= declaration.BASELINE:
            return bridges
    raise RuntimeError(f"Broken upgrade chain: no available bridge from {declaration.BASELINE} to {minimum}")
