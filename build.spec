import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path.cwd()
sys.path.insert(0, str(ROOT))

from PyInstaller.building.api import COLLECT, EXE, PYZ
from PyInstaller.building.build_main import Analysis
from PyInstaller.config import CONF

from app.version import UPDATER_PROTOCOL

APP_NAME = "wplace-auto-painter"
UPDATER_NAME = "wplace-auto-painter-updater"
EXECUTABLE_SUFFIX = ".exe" if sys.platform == "win32" else ""
APP_ENTRYPOINT = ROOT / "main.py"
UPDATER_ENTRYPOINT = ROOT / "app" / "update_helper.py"
ASSETS = ROOT / "app" / "assets"
ICON = ASSETS / "icon" / "gui.ico"
GENERATED_DIR = ROOT / "build" / "generated"
BUILD_INFO_FILE = GENERATED_DIR / "build_info.json"
WINDOWS_UNUSED_PYSIDE6_TARGETS = frozenset(
    {
        "PySide6/Qt6Network.dll",
        "PySide6/Qt6OpenGL.dll",
        "PySide6/Qt6Pdf.dll",
        "PySide6/Qt6Qml.dll",
        "PySide6/Qt6QmlMeta.dll",
        "PySide6/Qt6QmlModels.dll",
        "PySide6/Qt6QmlWorkerScript.dll",
        "PySide6/Qt6Quick.dll",
        "PySide6/Qt6VirtualKeyboard.dll",
        "PySide6/QtNetwork.pyd",
        "PySide6/opengl32sw.dll",
        "PySide6/plugins/generic/qtuiotouchplugin.dll",
        "PySide6/plugins/iconengines/qsvgicon.dll",
        "PySide6/plugins/imageformats/qgif.dll",
        "PySide6/plugins/imageformats/qicns.dll",
        "PySide6/plugins/imageformats/qpdf.dll",
        "PySide6/plugins/imageformats/qsvg.dll",
        "PySide6/plugins/imageformats/qtga.dll",
        "PySide6/plugins/imageformats/qtiff.dll",
        "PySide6/plugins/imageformats/qwbmp.dll",
        "PySide6/plugins/imageformats/qwebp.dll",
        "PySide6/plugins/networkinformation/qnetworklistmanager.dll",
        "PySide6/plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll",
        "PySide6/plugins/platforms/qdirect2d.dll",
        "PySide6/plugins/platforms/qminimal.dll",
        "PySide6/plugins/platforms/qoffscreen.dll",
        "PySide6/plugins/styles/qmodernwindowsstyle.dll",
        "PySide6/plugins/tls/qcertonlybackend.dll",
        "PySide6/plugins/tls/qopensslbackend.dll",
        "PySide6/plugins/tls/qschannelbackend.dll",
    }
)
WINDOWS_UNUSED_PYSIDE6_PREFIXES = ("PySide6/translations/",)
LINUX_UNUSED_PYSIDE6_TARGETS = frozenset(
    # PyInstaller also collects top-level symlinks to the Qt shared libraries.
    f"{prefix}{library}"
    for prefix in ("", "PySide6/Qt/lib/")
    for library in (
        "libQt6Network.so.6",
        "libQt6OpenGL.so.6",
        "libQt6Pdf.so.6",
        "libQt6Qml.so.6",
        "libQt6QmlMeta.so.6",
        "libQt6QmlModels.so.6",
        "libQt6QmlWorkerScript.so.6",
        "libQt6Quick.so.6",
        "libQt6VirtualKeyboard.so.6",
        "libQt6VirtualKeyboardQml.so.6",
    )
) | frozenset(
    {
        "PySide6/QtNetwork.abi3.so",
        "PySide6/Qt/plugins/generic/libqtuiotouchplugin.so",
        "PySide6/Qt/plugins/iconengines/libqsvgicon.so",
        "PySide6/Qt/plugins/imageformats/libqgif.so",
        "PySide6/Qt/plugins/imageformats/libqicns.so",
        "PySide6/Qt/plugins/imageformats/libqpdf.so",
        "PySide6/Qt/plugins/imageformats/libqsvg.so",
        "PySide6/Qt/plugins/imageformats/libqtga.so",
        "PySide6/Qt/plugins/imageformats/libqtiff.so",
        "PySide6/Qt/plugins/imageformats/libqwbmp.so",
        "PySide6/Qt/plugins/imageformats/libqwebp.so",
        "PySide6/Qt/plugins/platforminputcontexts/libqtvirtualkeyboardplugin.so",
        "PySide6/Qt/plugins/platforms/libqminimal.so",
        "PySide6/Qt/plugins/platforms/libqoffscreen.so",
    }
)
LINUX_UNUSED_PYSIDE6_PREFIXES = (
    "PySide6/Qt/translations/",
    "PySide6/Qt/plugins/networkinformation/",
    "PySide6/Qt/plugins/tls/",
)

type TocEntry = tuple[str, str, str]


def prune_pyside6(entries: list[TocEntry]) -> list[TocEntry]:
    match sys.platform:
        case "win32":
            targets = WINDOWS_UNUSED_PYSIDE6_TARGETS
            prefixes = WINDOWS_UNUSED_PYSIDE6_PREFIXES
        case "linux":
            targets = LINUX_UNUSED_PYSIDE6_TARGETS
            prefixes = LINUX_UNUSED_PYSIDE6_PREFIXES
        case _:
            return entries

    def is_unused(entry: TocEntry) -> bool:
        target = entry[0].replace("\\", "/")
        return target in targets or target.startswith(prefixes)

    return [entry for entry in entries if not is_unused(entry)]


def read_project_version() -> str:
    with ROOT.joinpath("pyproject.toml").open("rb") as file:
        version = tomllib.load(file)["project"]["version"]
    if not isinstance(version, str) or not version:
        raise RuntimeError("Invalid project version")
    return version


def read_commit_hash() -> str:
    commit = os.getenv("BUILD_COMMIT")
    if commit is None:
        git = shutil.which("git")
        if git is None:
            raise RuntimeError("Git is not available")
        process = subprocess.run(  # noqa: S603
            [git, "rev-parse", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        commit = process.stdout.strip()
    if len(commit) != 40 or any(char not in "0123456789abcdef" for char in commit.lower()):
        raise RuntimeError("Invalid build commit hash")
    return commit.lower()


def write_build_info() -> dict[str, object]:
    version = read_project_version()
    tag = os.getenv("BUILD_TAG", f"v{version}")
    if tag != f"v{version}":
        raise RuntimeError(f"Build tag {tag!r} does not match project version {version!r}")

    build_info: dict[str, object] = {
        "version": version,
        "tag": tag,
        "commit": read_commit_hash(),
        "updater_protocol": UPDATER_PROTOCOL,
    }
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    BUILD_INFO_FILE.write_text(json.dumps(build_info, indent=2) + "\n", encoding="utf-8")
    return build_info


def build_updater() -> EXE:
    analysis = Analysis(
        scripts=[UPDATER_ENTRYPOINT],
        pathex=[ROOT],
        binaries=[],
        datas=[],
        hiddenimports=[],
        hookspath=[],
        hooksconfig={},
        runtime_hooks=[],
        excludes=[],
        noarchive=False,
        optimize=0,
    )

    pyz = PYZ(analysis.pure)
    executable = EXE(
        pyz,
        analysis.scripts,
        analysis.binaries,
        analysis.datas,
        [],
        name=UPDATER_NAME,
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )

    return executable  # noqa: RET504


def build_app(updater_file: Path) -> COLLECT:
    if not updater_file.is_file():
        raise RuntimeError(f"Update helper is not available: {updater_file}")

    build_info = write_build_info()

    analysis = Analysis(
        scripts=[APP_ENTRYPOINT],
        pathex=[ROOT],
        binaries=[],
        datas=[
            (ASSETS, ASSETS.relative_to(ROOT)),
            (BUILD_INFO_FILE, ASSETS.relative_to(ROOT)),
            (updater_file, ASSETS.relative_to(ROOT) / "updater"),
        ],
        hiddenimports=[],
        hookspath=[],
        hooksconfig={},
        runtime_hooks=[],
        excludes=["PySide6.QtNetwork"] if sys.platform in {"win32", "linux"} else [],
        noarchive=False,
        optimize=0,
    )
    analysis.binaries = prune_pyside6(analysis.binaries)
    analysis.datas = prune_pyside6(analysis.datas)

    pyz = PYZ(analysis.pure)
    executable = EXE(
        pyz,
        analysis.scripts,
        [],
        exclude_binaries=True,
        name=APP_NAME,
        icon=ICON,
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        contents_directory="_internal",
    )
    collection = COLLECT(
        executable,
        analysis.binaries,
        analysis.datas,
        strip=False,
        upx=False,
        name=APP_NAME,
    )

    bundle_dir = Path(str(CONF["distpath"])) / APP_NAME
    package_manifest = build_info | {
        "schema_version": 1,
        "executable": f"{APP_NAME}{EXECUTABLE_SUFFIX}",
        "managed_entries": [
            f"{APP_NAME}{EXECUTABLE_SUFFIX}",
            "_internal",
            "package-manifest.json",
        ],
    }
    bundle_dir.joinpath("package-manifest.json").write_text(
        json.dumps(package_manifest, indent=2) + "\n",
        encoding="utf-8",
    )

    return collection


build_target = os.getenv("BUILD_TARGET", "")
print(f"Build target: {build_target!r}")

match build_target:
    case "updater":
        build_updater()
    case "app":
        updater_file = Path(
            os.getenv("UPDATE_HELPER_PATH", Path(str(CONF["distpath"])) / f"{UPDATER_NAME}{EXECUTABLE_SUFFIX}")
        )
        build_app(updater_file)
    case "" | "all":
        updater = build_updater()
        assert updater.name is not None
        build_app(Path(updater.name))
    case _:
        raise RuntimeError(f"Invalid build target: {build_target!r}")
