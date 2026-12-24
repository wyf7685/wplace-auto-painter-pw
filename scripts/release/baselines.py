"""Collect verified prior release indices as optional incremental update baselines."""

import subprocess
import sys
import time

from packaging.version import Version

from app.update.errors import IncrementalError, UpdateError

from . import declaration, git, github, history
from .declaration import UpdateDeclaration
from .update_data import UpdateDataBaseline

MAX_BASELINE_RELEASES = 10
OPTIONAL_HISTORY_ERRORS = (
    UpdateError,
    IncrementalError,
    RuntimeError,
    TypeError,
    ValueError,
    OSError,
    subprocess.SubprocessError,
)


def collect_update_data_baselines(current: UpdateDeclaration) -> list[UpdateDataBaseline]:
    with history.deadline.set(time.monotonic() + history.HISTORY_BUDGET_SECONDS):
        return _collect_baselines(current)


def _collect_baselines(current: UpdateDeclaration) -> list[UpdateDataBaseline]:
    try:
        versions = git.merged_release_versions(
            current.version,
            timeout=history.limit_timeout(git.GIT_TIMEOUT_SECONDS),
        )
    except OPTIONAL_HISTORY_ERRORS as exc:
        print(f"Skipping unavailable release tag history: {type(exc).__name__}", file=sys.stderr)
        return []
    target = Version(current.version)
    minimum = Version(current.min_upgrade_version)
    candidates: list[tuple[str, UpdateDeclaration]] = []
    # Only a known ineligible declaration can pass the 60% budget to an older tag.
    previous_tag: str | None = None
    for version in versions:
        if version >= target:
            continue
        if version < minimum:
            break
        if history.expired():
            break
        tag = f"v{version}"
        try:
            source = git.read_tag_pyproject(tag, timeout=history.limit_timeout(git.GIT_TIMEOUT_SECONDS))
        except OPTIONAL_HISTORY_ERRORS as exc:
            previous_tag = previous_tag or tag
            print(f"Skipping unreadable declaration for {tag}: {type(exc).__name__}", file=sys.stderr)
            continue
        try:
            candidate = declaration.parse_declaration(source)
        except (TypeError, ValueError) as exc:
            print(f"Skipping unusable declaration for {tag}: {type(exc).__name__}", file=sys.stderr)
            continue
        if candidate is None or candidate.version != str(version):
            continue
        previous_tag = previous_tag or tag
        candidates.append((tag, candidate))
        if len(candidates) >= MAX_BASELINE_RELEASES:
            break

    baselines: list[UpdateDataBaseline] = []
    for tag, candidate in candidates:
        if history.expired():
            print("Optional release history budget exhausted", file=sys.stderr)
            break
        try:
            published = history.read_eligible_release(tag, candidate)
        except OPTIONAL_HISTORY_ERRORS as exc:
            print(f"Skipping unavailable release history for {tag}: {type(exc).__name__}", file=sys.stderr)
            continue
        if published is None:
            print(f"Skipping unavailable release {tag}", file=sys.stderr)
            continue
        release, manifest = published
        spec = manifest.update_data
        if spec is None or not spec.supported:
            print(f"Skipping historical release without update data: {tag}", file=sys.stderr)
            continue
        remote = github.get_remote_release_asset(spec.name, release)
        if (
            remote is None
            or remote.get("state") != "uploaded"
            or remote.get("size") != spec.size
            or remote.get("digest") not in (None, f"sha256:{spec.sha256}")
        ):
            print(f"Skipping release with unavailable update data: {tag}", file=sys.stderr)
            continue
        try:
            index = history.fetch_update_data_index(tag, manifest)
        except OPTIONAL_HISTORY_ERRORS as exc:
            print(f"Skipping unreadable update data for {tag}: {type(exc).__name__}", file=sys.stderr)
            continue
        baselines.append(UpdateDataBaseline(index=index, previous=tag == previous_tag))
    return baselines
