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


def ensure_runtime_directories() -> None:
    for path in (DATA_DIR, LOGS_DIR, TEMPLATES_DIR, USER_CONTEXT_DIR, UPDATES_DIR):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                path.chmod(0o700)
