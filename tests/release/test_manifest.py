import argparse
import json
import subprocess
import time
from pathlib import Path

import pytest

from app.const import APP_NAME
from app.update.model import (
    UPDATE_DATA_NAME,
    UpdateManifest,
)
from scripts.release import git as git_tools
from scripts.release import github, package, publish
from scripts.release.manifest import build_manifest

from .helpers import (
    platform_files,
    project_source,
    read_generated,
    write_test_archive,
)


def tag_first_release(root: Path, version: str) -> str:
    git = git_tools.run_git
    (root / "pyproject.toml").write_text(project_source(version, "0.2.0", 1), encoding="utf-8")
    git("add", "pyproject.toml")
    git("commit", "-m", version)
    git("tag", "-a", f"v{version}", "-m", version)
    return git("rev-parse", "HEAD")


def fake_publish(
    monkeypatch: pytest.MonkeyPatch,
    assets: list[publish.ReleaseAsset],
) -> tuple[dict[str, dict[str, object]], dict[str, bool]]:
    remote_assets: dict[str, dict[str, object]] = {}
    published = {"value": False}

    def fake_run_gh(
        *arguments: str,
        check: bool = True,
        capture_output: bool = False,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del check, capture_output, timeout
        if arguments[:2] == ("release", "view"):
            payload = {"isDraft": not published["value"], "assets": list(remote_assets.values())}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")
        if arguments[:2] == ("release", "edit"):
            assert all(asset.path.name in remote_assets for asset in assets)
            published["value"] = True
            return subprocess.CompletedProcess(arguments, 0, "", "")
        raise AssertionError(f"Unexpected GitHub CLI call: {arguments}")

    def fake_upload(_release: dict[str, object], asset: publish.ReleaseAsset) -> None:
        remote_assets[asset.path.name] = {
            "name": asset.path.name,
            "size": asset.size,
            "digest": asset.digest,
            "state": "uploaded",
        }

    monkeypatch.setattr(github, "run_gh", fake_run_gh)
    monkeypatch.setattr(publish, "upload_release_asset_data", fake_upload)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    return remote_assets, published


@pytest.mark.parametrize("platform", package.PLATFORM_SUFFIXES)
@pytest.mark.parametrize(
    "case", ["version", "tag", "commit", "protocol", "executable", "entries", "missing", "malformed", "contents"]
)
def test_bad_package_blocks_manifest_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, case: str
) -> None:
    version = "0.3.5"
    commit = "a" * 40
    monkeypatch.setattr(git_tools, "tag_commit", lambda _: commit)
    monkeypatch.setattr(git_tools, "merged_release_versions", lambda *_args, **_kwargs: [])
    monkeypatch.setattr("scripts.release.declaration.PROJECT_ROOT", tmp_path)
    (tmp_path / "pyproject.toml").write_text(project_source(version, "0.2.0", 1), encoding="utf-8")
    for key, suffix in package.PLATFORM_SUFFIXES.items():
        files = platform_files(key, {"runtime": b"app"}, version=version, commit=commit)
        if key == platform:
            data = json.loads(files.pop("package-manifest.json"))
            if case == "version":
                data.update(version="0.3.4", tag="v0.3.4")
            elif case == "tag":
                data["tag"] = "v0.3.4"
            elif case == "commit":
                data["commit"] = "b" * 40
            elif case == "protocol":
                data["updater_protocol"] = 2
            elif case == "executable":
                data["executable"] = "package-manifest.json"
            elif case == "entries":
                data["managed_entries"].remove("_internal")
            elif case == "malformed":
                data = {}
            elif case == "contents":
                del files["_internal/runtime"]
            if case != "missing":
                files["package-manifest.json"] = json.dumps(data).encode()
        write_test_archive(tmp_path / f"{APP_NAME}-v{version}-{key}{suffix}", files, modes={APP_NAME: 0o755})
    output = tmp_path / "update-manifest.json"
    with pytest.raises(ValueError, match=r"(?i)package|managed entries|tag"):
        build_manifest(argparse.Namespace(assets_dir=tmp_path, output=output, tag=f"v{version}", commit=commit))
    assert not output.exists()
    assert not (tmp_path / UPDATE_DATA_NAME).exists()


def test_build_manifest_generates_index_only_first_release_cross_platform(
    release_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    version = "0.3.5"
    commit = tag_first_release(release_repo, version)
    assets_dir = release_repo / "release"
    assets_dir.mkdir()
    windows_files = platform_files("windows-x86_64", {"windows-only.dll": b"win"}, commit=commit)
    linux_files = platform_files("linux-x86_64", {"linux-only.so": b"linux"}, commit=commit)
    for platform, suffix, files in [
        ("windows-x86_64", ".zip", windows_files),
        ("linux-x86_64", ".tar.gz", linux_files),
    ]:
        path = assets_dir / f"{APP_NAME}-v{version}-{platform}{suffix}"
        write_test_archive(path, files, modes={APP_NAME: 0o755})

    build_manifest(
        argparse.Namespace(
            assets_dir=assets_dir,
            output=assets_dir / "update-manifest.json",
            tag=f"v{version}",
            commit=commit,
        )
    )
    manifest = UpdateManifest.model_validate_json((assets_dir / "update-manifest.json").read_text("utf-8"))
    assert manifest.update_data is not None
    assert manifest.update_data.name == UPDATE_DATA_NAME
    assert manifest.update_data.format == 1
    assert manifest.update_data.index.size == manifest.update_data.size
    raw, index = read_generated(assets_dir, version, commit, manifest.update_data)
    assert len(raw) == manifest.update_data.size
    assert list(index.platforms) == list(package.PLATFORM_SUFFIXES)
    for platform, expected, forbidden in [
        ("windows-x86_64", "_internal/windows-only.dll", "_internal/linux-only.so"),
        ("linux-x86_64", "_internal/linux-only.so", "_internal/windows-only.dll"),
    ]:
        platform_index = index.platforms[platform]
        paths = {entry.path for entry in platform_index.files}
        assert expected in paths
        assert forbidden not in paths
        if platform == "windows-x86_64":
            assert all(entry.mode is None for entry in platform_index.files)
        assert platform_index.segments == []
        assert platform_index.baselines == []

    asset_names = [asset.path.name for asset in publish.get_release_assets(assets_dir)]
    assert UPDATE_DATA_NAME in asset_names
    remote_assets, published = fake_publish(monkeypatch, publish.get_release_assets(assets_dir))
    publish.publish_release(argparse.Namespace(assets_dir=assets_dir, tag=f"v{version}"))
    assert UPDATE_DATA_NAME in remote_assets
    assert published["value"] is True
