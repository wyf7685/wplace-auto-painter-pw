import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from importlib.metadata import version
from pathlib import Path

ROOT = Path.cwd().resolve()
sys.path.insert(0, str(ROOT))

from PyInstaller.building.api import COLLECT, EXE, PYZ
from PyInstaller.building.build_main import Analysis
from PyInstaller.config import CONF

from app import assets
from app.const import APP_NAME, EXECUTABLE_SUFFIX, UPDATER_NAME
from app.i18n import LanguageCode
from app.update.helper import HelperDigest
from app.version import UPDATER_PROTOCOL
from scripts.release.declaration import read_required_updater_protocol

APP_ENTRYPOINT = ROOT / "main.py"
UPDATER_ENTRYPOINT = ROOT / "app" / "update_helper.py"
GENERATED_DIR = ROOT / "build" / "generated"
WINDOWS_UNUSED_PYSIDE6_TARGETS = frozenset(
    {
        "PySide6/Qt6OpenGL.dll",
        "PySide6/Qt6Pdf.dll",
        "PySide6/Qt6Qml.dll",
        "PySide6/Qt6QmlMeta.dll",
        "PySide6/Qt6QmlModels.dll",
        "PySide6/Qt6QmlWorkerScript.dll",
        "PySide6/Qt6Quick.dll",
        "PySide6/Qt6VirtualKeyboard.dll",
        "PySide6/opengl32sw.dll",
        "PySide6/plugins/generic/qtuiotouchplugin.dll",
        "PySide6/plugins/imageformats/qgif.dll",
        "PySide6/plugins/imageformats/qicns.dll",
        "PySide6/plugins/imageformats/qpdf.dll",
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
    }
)
WINDOWS_UNUSED_PYSIDE6_PREFIXES = ("PySide6/translations/",)
LINUX_UNUSED_PYSIDE6_TARGETS = frozenset(
    # PyInstaller also collects top-level symlinks to the Qt shared libraries.
    f"{prefix}{library}"
    for prefix in ("", "PySide6/Qt/lib/")
    for library in (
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
        "PySide6/Qt/plugins/generic/libqtuiotouchplugin.so",
        "PySide6/Qt/plugins/imageformats/libqgif.so",
        "PySide6/Qt/plugins/imageformats/libqicns.so",
        "PySide6/Qt/plugins/imageformats/libqpdf.so",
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


def collect_build_info(updater_file: Path) -> frozendict[str, object]:
    version = read_project_version()
    tag = os.getenv("BUILD_TAG", f"v{version}")
    if tag != f"v{version}":
        raise RuntimeError(f"Build tag {tag!r} does not match project version {version!r}")

    with updater_file.open("rb") as stream:
        helper = HelperDigest.from_stream(stream)
    return frozendict(
        version=version,
        tag=tag,
        commit=read_commit_hash(),
        updater_protocol=UPDATER_PROTOCOL,
        update_helper=frozendict(helper.model_dump()),
    )


def build_updater() -> EXE:
    print(f"Python {sys.version}; PyInstaller {version('pyinstaller')}; hooks {version('pyinstaller-hooks-contrib')}")
    if sys.platform == "linux":
        for tool in ("objcopy", "ldd"):
            print(subprocess.check_output([tool, "--version"], text=True).splitlines()[0])  # noqa: S603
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


def browser_scripts() -> list[Path]:
    spec = json.loads((ROOT / "scripts/browser/spec.json").read_text(encoding="utf-8"))
    if not isinstance(spec, dict) or not all(isinstance(group, list) for group in spec.values()):
        raise ValueError("Browser spec must map script groups to arrays")

    names = [name for group in spec.values() for name in group]
    if not names:
        raise ValueError("Browser spec has no entries")
    for name in names:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise ValueError(f"Invalid browser script name: {name!r}")
    if len(set(names)) != len(names):
        raise ValueError("Duplicate browser script in spec")

    scripts = [assets.ROOT / assets.SCRIPTS / f"{name}.js" for name in names]
    for script in scripts:
        if not script.is_file() or not script.stat().st_size:
            raise RuntimeError(f"Missing or empty browser script: {script}. Run 'uv run poe build-browser-scripts'.")
    return scripts


def bundle_assets(
    build_info: frozendict[str, object], locales: list[Path], scripts: list[Path]
) -> tuple[Path, list[str]]:
    source = GENERATED_DIR / "source"
    package = source / assets.GENERATED
    for directory in (package, package / assets.LOCALES, package / assets.SCRIPTS):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "__init__.py").write_text("# Generated by build.spec\n", encoding="utf-8")

    modules: list[str] = []

    def emit(module: str, attribute: str, value: str | frozendict[str, object]) -> None:
        target = package.joinpath(*module.split(".")).with_suffix(".py")
        target.write_text(f"{attribute} = {value!r}\n", encoding="utf-8")
        modules.append(f"{assets.GENERATED}.{module}")

    emit(assets.BUILD_INFO_MODULE, "BUILD_INFO", build_info)
    for path in locales:
        locale = json.loads(path.read_text(encoding="utf-8"), object_hook=frozendict)
        if not isinstance(locale, frozendict) or not all(isinstance(value, str) for value in locale.values()):
            raise ValueError(f"Invalid locale file: {path}")
        emit(f"{assets.LOCALES}.{path.stem}", "LOCALE", locale)
    for path in scripts:
        emit(f"{assets.SCRIPTS}.{path.stem}", "SCRIPT", path.read_text(encoding="utf-8"))
    return source, modules


def build_app(updater_file: Path) -> COLLECT:
    if not updater_file.is_file():
        raise RuntimeError(f"Update helper is not available: {updater_file}")

    locales = [assets.ROOT / assets.LOCALES / f"{code.value}.json" for code in LanguageCode]
    scripts = browser_scripts()
    build_info = collect_build_info(updater_file)
    generated_source, imports = bundle_assets(build_info, locales, scripts)

    bundle_dir = Path(str(CONF["distpath"])) / APP_NAME
    analysis = Analysis(
        scripts=[APP_ENTRYPOINT],
        pathex=[ROOT, generated_source],
        binaries=[],
        datas=[
            (assets.ICON, assets.ICON.parent.relative_to(ROOT)),
            (updater_file, assets.UPDATE_HELPER.parent.relative_to(ROOT)),
        ],
        hiddenimports=imports,
        hookspath=[],
        hooksconfig={},
        runtime_hooks=[],
        excludes=[],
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
        icon=assets.ICON,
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

    executable_name = f"{APP_NAME}{EXECUTABLE_SUFFIX}"
    subprocess.run(  # noqa: S603
        [bundle_dir / executable_name, "--check-assets", json.dumps(build_info), *locales, *scripts],
        check=True,
        timeout=30,
    )
    package_manifest = build_info | {
        "schema_version": 1,
        "updater_protocol": read_required_updater_protocol(),
        "executable": executable_name,
        "managed_entries": [
            executable_name,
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
