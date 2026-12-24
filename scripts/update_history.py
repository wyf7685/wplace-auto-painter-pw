"""Trusted GitHub release history transport for incremental update data."""

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextvars import ContextVar
from http.client import HTTPException
from typing import Any
from urllib.parse import quote
lazy import queue
lazy import threading

from app.const import APP_NAME, REPOSITORY_NAME, REPOSITORY_OWNER
from app.update.container import UpdateDataIndex, decode_index
from app.update.errors import UpdateError
from app.update.model import UpdateDataSpec, UpdateManifest
from app.update.release import validate_url

RANGE_TIMEOUT_SECONDS = 60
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


class _TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Any,
        fp: Any,
        code: Any,
        msg: Any,
        headers: Any,
        newurl: str,
    ) -> Any:
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_index_range(
    url: str,
    offset: int,
    length: int,
    total: int,
    *,
    timeout: float = RANGE_TIMEOUT_SECONDS,
) -> bytes:
    """Fetch and validate one HTTP byte range from a trusted release asset URL."""
    if offset < 0 or length <= 0 or total < offset + length:
        raise ValueError("Invalid update index range")
    request = urllib.request.Request(  # noqa: S310 - validate_url restricts HTTPS GitHub hosts
        validate_url(url),
        headers={
            "Accept": "application/octet-stream",
            "Accept-Encoding": "identity",
            "Range": f"bytes={offset}-{offset + length - 1}",
            "User-Agent": f"{APP_NAME}-release",
        },
    )
    opener = urllib.request.build_opener(_TrustedRedirectHandler)
    try:
        with opener.open(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range") or "")
                if (
                    match is None
                    or int(match[1]) != offset
                    or int(match[2]) != offset + length - 1
                    or int(match[3]) != total
                ):
                    raise RuntimeError("Invalid update index range response")
            elif status != 200 or offset != 0 or length != total:
                raise RuntimeError("Unexpected update index range response")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise RuntimeError("Unexpected update index encoding")
            data = response.read(length + 1)
    except UpdateError, RuntimeError:
        raise
    except urllib.error.URLError, OSError, ValueError, EOFError, HTTPException:
        raise RuntimeError("Unable to fetch update index range") from None
    if not isinstance(data, bytes) or len(data) != length:
        raise RuntimeError("Unexpected update index response length")
    return data


def _read_release_rest(tag: str, run_gh: Callable[..., Any]) -> dict[str, object]:
    endpoint = f"repos/{REPOSITORY_OWNER}/{REPOSITORY_NAME}/releases/tags/{quote(tag, safe='')}"
    process = run_gh("api", endpoint, check=False, capture_output=True, timeout=30)
    if process.returncode != 0:
        message = (process.stderr or "").strip()
        raise RuntimeError(f"Unable to inspect release {tag}: {message or 'unknown GitHub CLI error'}")
    release = json.loads(process.stdout)
    if not isinstance(release, dict):
        raise TypeError("GitHub release metadata must be an object")
    return release


def update_data_download_url(tag: str, spec: UpdateDataSpec, run_gh: Callable[..., Any]) -> str:
    release = _read_release_rest(tag, run_gh)
    if release.get("tag_name") != tag or release.get("draft") is not False or release.get("prerelease") is not False:
        raise RuntimeError(f"Release metadata is not stable: {tag}")
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise TypeError("GitHub release assets must be a list")
    remote = next(
        (asset for asset in assets if isinstance(asset, dict) and asset.get("name") == spec.name),
        None,
    )
    if remote is None or remote.get("state") != "uploaded" or remote.get("size") != spec.size:
        raise RuntimeError(f"Update data asset is unavailable: {spec.name}")
    digest = remote.get("digest")
    if digest not in (None, f"sha256:{spec.sha256}"):
        raise RuntimeError(f"Update data asset digest does not match manifest: {spec.name}")
    url = remote.get("browser_download_url")
    if not isinstance(url, str) or not url:
        raise RuntimeError(f"Update data asset URL is unavailable: {spec.name}")
    return validate_url(url)


def fetch_update_data_index(
    tag: str,
    manifest: UpdateManifest,
    run_gh: Callable[..., Any],
) -> UpdateDataIndex:
    spec = manifest.update_data
    if spec is None or not spec.supported:
        raise ValueError(f"Release has no supported update data: {tag}")
    url = update_data_download_url(tag, spec, run_gh)
    return decode_index(_read_index(url, spec), manifest)


def _read_index(url: str, spec: UpdateDataSpec) -> bytes:
    end = deadline.get()
    if end is None:
        return fetch_index_range(url, 0, spec.index.size, spec.size)

    # urllib bounds individual socket operations, not a slow trickle or a redirect chain.
    timeout = limit_timeout(RANGE_TIMEOUT_SECONDS)
    result: queue.SimpleQueue[bytes | Exception] = queue.SimpleQueue()

    def read() -> None:
        try:
            result.put(fetch_index_range(url, 0, spec.index.size, spec.size, timeout=timeout))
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
