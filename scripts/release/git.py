"""Git history queries for release tooling."""

import re
lazy import shutil
lazy import subprocess

lazy from packaging.version import Version

from app.const import PROJECT_ROOT
from app.update.model import STABLE_VERSION

GIT_TIMEOUT_SECONDS = 30


def run_git(*arguments: str, timeout: float = GIT_TIMEOUT_SECONDS) -> str:
    executable = shutil.which("git")
    if executable is None:
        raise RuntimeError("Git is unavailable")
    return subprocess.run(  # noqa: S603
        [executable, *arguments],
        cwd=PROJECT_ROOT,
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=timeout,
    ).stdout.strip()


def tag_commit(tag: str, *, timeout: float = GIT_TIMEOUT_SECONDS) -> str:
    return run_git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}", timeout=timeout)


def merged_release_versions(version: str, *, timeout: float = GIT_TIMEOUT_SECONDS) -> list[Version]:
    """Return stable release versions reachable from the given version tag, newest first."""
    tags = run_git("tag", "--merged", f"refs/tags/v{version}", "--list", "v*", timeout=timeout)
    return sorted(
        (
            Version(tag[1:])
            for tag in tags.splitlines()
            if tag.startswith("v") and re.fullmatch(STABLE_VERSION, tag[1:])
        ),
        reverse=True,
    )


def read_tag_pyproject(tag: str, *, timeout: float = GIT_TIMEOUT_SECONDS) -> str:
    return run_git("show", f"refs/tags/{tag}:pyproject.toml", timeout=timeout)
