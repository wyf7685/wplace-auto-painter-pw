import dataclasses
import functools
lazy import json
lazy import shutil
lazy import subprocess
lazy import tomllib

from app.const import ASSETS_DIR, IS_FROZEN, PROJECT_ROOT

BUILD_INFO_FILE, UNKNOWN_VERSION, UPDATER_PROTOCOL = ASSETS_DIR / "build_info.json", "unknown", 2


@dataclasses.dataclass(frozen=True)
class BuildInfo:
    version: str
    tag: str
    commit: str | None
    updater_protocol: int


def _git_sha() -> str | None:
    if IS_FROZEN or not (git := shutil.which("git")):
        return None
    try:
        p = subprocess.run([git, "rev-parse", "HEAD"], cwd=PROJECT_ROOT, capture_output=True, text=True)  # noqa: S603
        return (p.stdout.strip() or None) if p.returncode == 0 else None
    except OSError:
        return None


@functools.cache
def get_build_info() -> BuildInfo | None:
    if IS_FROZEN:
        try:
            d = json.loads(BUILD_INFO_FILE.read_text("utf-8"))
            v, t, c, pr = d["version"], d["tag"], d.get("commit"), d["updater_protocol"]
            ok = isinstance(v, str) and v and isinstance(t, str) and t and (c is None or isinstance(c, str))
            return BuildInfo(v, t, c or None, pr) if ok and isinstance(pr, int) and pr >= 1 else None
        except OSError, json.JSONDecodeError, KeyError, TypeError:
            return None
    try:
        with PROJECT_ROOT.joinpath("pyproject.toml").open("rb") as f:
            raw = tomllib.load(f)["project"]["version"]
        ver = raw if isinstance(raw, str) and raw else UNKNOWN_VERSION
    except OSError, KeyError, TypeError, tomllib.TOMLDecodeError:
        ver = UNKNOWN_VERSION
    return BuildInfo(ver, f"v{ver}", _git_sha(), UPDATER_PROTOCOL)


def get_commit_hash() -> str | None:
    return i.commit if (i := get_build_info()) else None


def get_app_version() -> str:
    return i.version if (i := get_build_info()) else UNKNOWN_VERSION


def get_version_display() -> str:
    ver, sha = get_app_version(), get_commit_hash()
    return f"v{ver} ({sha[:7]})" if sha else f"v{ver}"
