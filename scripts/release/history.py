"""Release history eligibility and optional query budget management."""

import time
from contextvars import ContextVar
lazy import queue
lazy import threading

from pydantic import ValidationError

from app.const import APP_NAME
from app.update.container import UpdateDataIndex, decode_index
from app.update.model import UpdateDataSpec, UpdateManifest

from . import git, github
from .declaration import UpdateDeclaration
from .package import PLATFORM_SUFFIXES

HISTORY_BUDGET_SECONDS = 300
deadline: ContextVar[float | None] = ContextVar("history_deadline", default=None)


def expired() -> bool:
    end = deadline.get()
    return end is not None and time.monotonic() >= end


def limit_timeout(seconds: int) -> float:
    end = deadline.get()
    if end is None:
        return seconds
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Optional release history budget exhausted")
    return min(seconds, remaining)


def _read_index(url: str, spec: UpdateDataSpec) -> bytes:
    end = deadline.get()
    if end is None:
        return github.fetch_index_range(url, 0, spec.index.size, spec.size)

    # urllib bounds individual socket operations, not a slow trickle or a redirect chain.
    timeout = limit_timeout(github.RANGE_TIMEOUT_SECONDS)
    result: queue.SimpleQueue[bytes | Exception] = queue.SimpleQueue()

    def read() -> None:
        try:
            result.put(github.fetch_index_range(url, 0, spec.index.size, spec.size, timeout=timeout))
        except Exception as exc:
            result.put(exc)

    threading.Thread(target=read, daemon=True).start()
    try:
        value = result.get(timeout=max(0, end - time.monotonic()))
    except queue.Empty:
        raise TimeoutError("Optional release history budget exhausted") from None
    if isinstance(value, Exception):
        raise value
    return value


def fetch_update_data_index(tag: str, manifest: UpdateManifest) -> UpdateDataIndex:
    spec = manifest.update_data
    if spec is None or not spec.supported:
        raise ValueError(f"Release has no supported update data: {tag}")
    url = github.update_data_download_url(
        tag,
        spec,
        timeout=limit_timeout(github.QUERY_TIMEOUT_SECONDS),
    )
    return decode_index(_read_index(url, spec), manifest)


def read_eligible_release(
    tag: str,
    candidate: UpdateDeclaration,
) -> tuple[dict[str, object], UpdateManifest] | None:
    release = github.read_release(tag, timeout=limit_timeout(github.QUERY_TIMEOUT_SECONDS))
    if (
        release is None
        or release.get("tagName") != tag
        or release.get("isDraft") is not False
        or release.get("isPrerelease") is not False
    ):
        return None
    remote = github.get_remote_release_asset("update-manifest.json", release)
    if remote is None or remote.get("state") != "uploaded":
        return None
    download = github.run_gh(
        "release",
        "download",
        tag,
        "--pattern",
        "update-manifest.json",
        "--output",
        "-",
        capture_output=True,
        timeout=limit_timeout(github.QUERY_TIMEOUT_SECONDS),
    )
    try:
        manifest = UpdateManifest.model_validate_json(download.stdout, strict=True)
    except ValidationError:
        return None
    if (
        manifest.tag != tag
        or manifest.version != candidate.version
        or manifest.min_upgrade_version != candidate.min_upgrade_version
        or manifest.updater_protocol != candidate.required_updater_protocol
        or manifest.commit != git.tag_commit(tag, timeout=limit_timeout(git.GIT_TIMEOUT_SECONDS))
    ):
        return None
    for platform, suffix in PLATFORM_SUFFIXES.items():
        asset = manifest.assets.get(platform)
        if asset is None or asset.name != f"{APP_NAME}-{tag}-{platform}{suffix}":
            return None
        remote_asset = github.get_remote_release_asset(asset.name, release)
        if remote_asset is None or remote_asset.get("state") != "uploaded" or remote_asset.get("size") != asset.size:
            return None
        if remote_asset.get("digest") not in (None, f"sha256:{asset.sha256}"):
            return None
    return release, manifest
