import contextlib
import os
import sys
from pathlib import Path

IS_FROZEN = bool(getattr(sys, "frozen", False))
APP_NAME = "wplace-auto-painter"
APP_ID = "com.wyf7685.wplace-auto-painter"
APP_NAME_HUMAN_READABLE = "WPlace Auto Painter"
UPDATER_NAME = f"{APP_NAME}-updater"
EXECUTABLE_SUFFIX = ".exe" if sys.platform == "win32" else ""
REPOSITORY_OWNER = "wyf7685"
REPOSITORY_NAME = "wplace-auto-painter-pw"
REPOSITORY_URL = f"https://github.com/{REPOSITORY_OWNER}/{REPOSITORY_NAME}"
REPOSITORY_RELEASES_URL = f"{REPOSITORY_URL}/releases"
REPOSITORY_API_URL = f"https://api.github.com/repos/{REPOSITORY_OWNER}/{REPOSITORY_NAME}"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
INSTALL_DIR = (Path(sys.executable).resolve().parent if IS_FROZEN else PROJECT_ROOT).resolve()
DATA_DIR = INSTALL_DIR / "data"
LOGS_DIR = INSTALL_DIR / "logs"
UPDATES_DIR = DATA_DIR / "updates"
TEMPLATES_DIR = DATA_DIR / "templates"
USER_CONTEXT_DIR = DATA_DIR / "user_context"
GLOBAL_CONFIG_FILE = DATA_DIR / "global.json"
USERS_CONFIG_FILE = DATA_DIR / "users.json"
GLOBAL_SCHEMA_FILE = DATA_DIR / ".global.schema.json"
USERS_SCHEMA_FILE = DATA_DIR / ".users.schema.json"
PACKAGE_MANIFEST_FILE = INSTALL_DIR / "package-manifest.json"

ASSETS_DIR = Path(__file__).parent.resolve() / "assets"


def ensure_runtime_directories() -> None:
    for path in (DATA_DIR, LOGS_DIR, TEMPLATES_DIR, USER_CONTEXT_DIR, UPDATES_DIR):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                path.chmod(0o700)


class Assets:
    icon = ASSETS_DIR / "icon" / "gui.ico"
    locales = ASSETS_DIR / "locales"
    build_info = ASSETS_DIR / "build_info.json"
    update_helper = ASSETS_DIR / "updater" / f"{UPDATER_NAME}{EXECUTABLE_SUFFIX}"

    def __init__(self) -> None:
        # Keyed by path, holding (mtime_ns, content) so edits are picked up without a restart.
        self._cache: dict[tuple[str, ...], tuple[int, str]] = {}

    def _read(self, *path: str) -> str:
        fp = ASSETS_DIR.joinpath(*path)
        if not fp.exists():
            if path[0] == "js" and not IS_FROZEN:
                raise FileNotFoundError(
                    f"Browser script not found: {fp}. Run 'npm ci' and 'uv run poe build-browser-scripts'."
                )
            raise FileNotFoundError(f"Asset not found: {fp}. Is the installation corrupted?")

        mtime = fp.stat().st_mtime_ns
        if (cached := self._cache.get(path)) is not None and cached[0] == mtime:
            return cached[1]

        content = fp.read_text("utf-8")
        self._cache[path] = (mtime, content)
        return content

    def album_hold(self) -> str:
        return self._read("js", "album_hold.js")

    def chunk_discovery(self) -> str:
        return self._read("js", "chunk_discovery.js")

    def module_verify(self) -> str:
        return self._read("js", "module_verify.js")

    def site_request(self) -> str:
        return self._read("js", "site_request.js")

    def page_init(self) -> str:
        return self._read("js", "page_init.js")

    def paint_init(self, patch_version: str) -> str:
        return self._read("js", "paint_init.js").replace("{{patch_version}}", patch_version)

    def position_map(self) -> str:
        return self._read("js", "position_map.js")

    def submit_bridge(self) -> str:
        return self._read("js", "submit_bridge.js")


assets = Assets()
