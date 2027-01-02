from pathlib import Path
lazy import json
lazy from importlib import import_module

from app.const import EXECUTABLE_SUFFIX, IS_FROZEN, UPDATER_NAME

ROOT = Path(__file__).resolve().parent
ICON = ROOT / "icon" / "gui.ico"
UPDATE_HELPER = ROOT / "updater" / f"{UPDATER_NAME}{EXECUTABLE_SUFFIX}"

GENERATED = "_wplace_assets"
BUILD_INFO_MODULE = "build_info"
LOCALES = "locales"
SCRIPTS = "scripts"


if IS_FROZEN:

    def load_build_info() -> frozendict[str, object] | None:
        try:
            return import_module(f"{GENERATED}.{BUILD_INFO_MODULE}").BUILD_INFO
        except ModuleNotFoundError:
            return None

    def load_locale(locale: str) -> frozendict[str, str] | None:
        try:
            return import_module(f"{GENERATED}.{LOCALES}.{locale}").LOCALE
        except ModuleNotFoundError:
            return None

    def _load_script(name: str) -> str:
        try:
            return import_module(f"{GENERATED}.{SCRIPTS}.{name}").SCRIPT
        except ModuleNotFoundError as exc:
            raise FileNotFoundError(f"Asset not found: {name}. Is the installation corrupted?") from exc

else:
    _scripts: dict[Path, tuple[int, str]] = {}

    def load_build_info() -> frozendict[str, object] | None:
        return None

    def load_locale(locale: str) -> frozendict[str, str] | None:
        try:
            loaded = json.loads((ROOT / LOCALES / f"{locale}.json").read_text(encoding="utf-8"))
        except OSError, ValueError, RecursionError:
            return None
        if not isinstance(loaded, dict):
            return None
        return frozendict((key, value) for key, value in loaded.items() if isinstance(value, str))

    def _load_script(name: str) -> str:
        path = ROOT / SCRIPTS / f"{name}.js"
        try:
            mtime = path.stat().st_mtime_ns
            if (cached := _scripts.get(path)) is not None and cached[0] == mtime:
                return cached[1]
            script = path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            _scripts.pop(path, None)
            raise FileNotFoundError(
                f"Browser script not found: {path}. Run 'npm ci' and 'uv run poe build-browser-scripts'."
            ) from exc
        _scripts[path] = (mtime, script)
        return script


def chunk_discovery() -> str:
    return _load_script("chunk_discovery")


def module_verify() -> str:
    return _load_script("module_verify")


def site_request() -> str:
    return _load_script("site_request")


def page_init() -> str:
    return _load_script("page_init")


def paint_init(patch_version: str) -> str:
    return _load_script("paint_init").replace("{{patch_version}}", patch_version)


def position_map() -> str:
    return _load_script("position_map")


def submit_bridge() -> str:
    return _load_script("submit_bridge")


def verify_bundle(expected_build_info: str, *sources: str) -> None:
    """Compare the frozen loaders' results with the build inputs."""
    info = load_build_info()
    if info is None or info != json.loads(expected_build_info):
        raise ValueError("Bundled build information differs from build inputs")
    for source in sources:
        path = Path(source)
        text = path.read_text(encoding="utf-8")
        matches = (
            load_locale(path.stem) == json.loads(text) if path.suffix == ".json" else _load_script(path.stem) == text
        )
        if not matches:
            raise ValueError(f"Bundled asset differs from source: {path}")


__all__ = [
    "BUILD_INFO_MODULE",
    "GENERATED",
    "ICON",
    "LOCALES",
    "ROOT",
    "SCRIPTS",
    "UPDATE_HELPER",
    "chunk_discovery",
    "load_build_info",
    "load_locale",
    "module_verify",
    "page_init",
    "paint_init",
    "position_map",
    "site_request",
    "submit_bridge",
    "verify_bundle",
]
