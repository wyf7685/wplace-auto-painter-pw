"""Keep managed browser profile upgrades isolated from rollback generations."""

import os
import re
import stat
from pathlib import Path
lazy from shutil import copy2
lazy from tempfile import TemporaryDirectory

lazy import anyio.from_thread
lazy import anyio.to_thread

lazy from app.exception import BrowserNotAvailable
lazy from app.log import logger

from . import const

# Match only these relative paths. Site-owned CacheStorage, IndexedDB and Service Worker data must survive.
_EXCLUDED = {
    "chromium": {
        "BrowserMetrics",
        "Crashpad",
        "Crash Reports",
        "GrShaderCache",
        "GraphiteDawnCache",
        "ShaderCache",
        "SingletonCookie",
        "SingletonLock",
        "SingletonSocket",
        "DevToolsActivePort",
        "Default/Cache",
        "Default/Code Cache",
        "Default/GPUCache",
        "Default/DawnGraphiteCache",
        "Default/DawnWebGPUCache",
    },
    "firefox": {
        "cache2",
        "startupCache",
        "shader-cache",
        "minidumps",
        "crashes",
        "parent.lock",
        ".parentlock",
        "lock",
    },
    "webkit": {"Cache"},
}


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directory_exists(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise BrowserNotAvailable(f"Unsafe browser profile directory: {path}")
    return True


def _copy_profile(source: Path, target: Path, excluded: set[str], prefix: str = "") -> None:
    target.mkdir(mode=0o700)
    with os.scandir(source) as entries:
        for entry in entries:
            anyio.from_thread.check_cancelled()
            relative = prefix + entry.name
            if relative in excluded:
                continue
            info = entry.stat(follow_symlinks=False)
            if _is_link(info):
                continue
            if stat.S_ISDIR(info.st_mode):
                _copy_profile(Path(entry.path), target / entry.name, excluded, relative + "/")
            elif stat.S_ISREG(info.st_mode):
                copy2(entry.path, target / entry.name)


def _prepare_managed(root: Path, name: str, executable: str) -> Path:
    # Use the installed build, not Playwright's package version or a mutable profile version file.
    build = Path(executable).relative_to(const.PLAYWRIGHT_BROWSERS_PATH.resolve()).parts[0]
    generation = re.compile(rf"{name}-([1-9][0-9]*)")
    match = generation.fullmatch(build)
    if match is None:
        raise BrowserNotAvailable(f"Unknown Playwright browser build: {build}")
    target = root / build
    if not _directory_exists(root) or _directory_exists(target):
        return target

    # Never feed a newer profile into an older engine, even after a skipped release.
    revision = int(match[1])
    previous = 0
    source = root / name
    for path in root.iterdir():
        if match := generation.fullmatch(path.name):
            candidate = int(match[1])
            if previous < candidate < revision:
                previous, source = candidate, path
    if not _directory_exists(source):
        return target

    logger.info(f"Copying browser profile from {source.name} to {build}")
    with TemporaryDirectory(dir=root, prefix=f".{build}-") as staging:
        staged = Path(staging) / "profile"
        _copy_profile(source, staged, _EXCLUDED[name])
        anyio.from_thread.check_cancelled()
        try:
            staged.rename(target)
        except OSError:
            # Another first launch may have published a complete generation meanwhile.
            if not _directory_exists(target):
                raise
    return target


async def prepare_profile(root: Path, name: str, channel: str | None, executable: str) -> Path:
    if channel is not None:
        return root / f"{name}_{channel}"
    try:
        return await anyio.to_thread.run_sync(_prepare_managed, root, name, executable)
    except OSError as exc:
        raise BrowserNotAvailable(f"Cannot prepare {name} profile: {exc}") from exc
