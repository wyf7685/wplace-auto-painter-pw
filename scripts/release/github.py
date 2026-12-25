"""GitHub release commands and trusted range transport for release tooling."""

import json
import re
import urllib.error
import urllib.request
from http.client import HTTPException
from typing import Any
from urllib.parse import quote
lazy import shutil
lazy import subprocess

from app.const import APP_NAME, REPOSITORY_NAME, REPOSITORY_OWNER
from app.update.errors import UpdateError
from app.update.model import UpdateDataSpec
from app.update.release import validate_url

QUERY_TIMEOUT_SECONDS = 30
RANGE_TIMEOUT_SECONDS = 60


def run_gh(
    *arguments: str,
    check: bool = True,
    capture_output: bool = False,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("gh")
    if executable is None:
        raise RuntimeError("GitHub CLI is unavailable")
    return subprocess.run(  # noqa: S603
        [executable, *arguments],
        check=check,
        capture_output=capture_output,
        text=True,
        timeout=timeout,
    )


def read_release(tag: str, *, timeout: float = QUERY_TIMEOUT_SECONDS) -> dict[str, object] | None:
    process = run_gh(
        "release",
        "view",
        tag,
        "--json",
        "tagName,isDraft,isPrerelease,assets,uploadUrl",
        check=False,
        capture_output=True,
        timeout=timeout,
    )
    if process.returncode != 0:
        message = (process.stderr or "").strip()
        if "release not found" in message.lower():
            return None
        raise RuntimeError(f"Unable to inspect release {tag}: {message or 'unknown GitHub CLI error'}")

    release = json.loads(process.stdout)
    if not isinstance(release, dict):
        raise TypeError("GitHub release metadata must be an object")
    return release


def get_remote_release_asset(name: str, release: dict[str, object]) -> dict[str, object] | None:
    remote_assets = release.get("assets")
    if not isinstance(remote_assets, list):
        raise TypeError("GitHub release assets must be a list")
    return next(
        (remote for remote in remote_assets if isinstance(remote, dict) and remote.get("name") == name),
        None,
    )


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


def _read_release_rest(tag: str, *, timeout: float = QUERY_TIMEOUT_SECONDS) -> dict[str, object]:
    endpoint = f"repos/{REPOSITORY_OWNER}/{REPOSITORY_NAME}/releases/tags/{quote(tag, safe='')}"
    process = run_gh("api", endpoint, check=False, capture_output=True, timeout=timeout)
    if process.returncode != 0:
        message = (process.stderr or "").strip()
        raise RuntimeError(f"Unable to inspect release {tag}: {message or 'unknown GitHub CLI error'}")
    release = json.loads(process.stdout)
    if not isinstance(release, dict):
        raise TypeError("GitHub release metadata must be an object")
    return release


def update_data_download_url(
    tag: str,
    spec: UpdateDataSpec,
    *,
    timeout: float = QUERY_TIMEOUT_SECONDS,
) -> str:
    release = _read_release_rest(tag, timeout=timeout)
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
