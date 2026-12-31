import argparse
import json
import subprocess
from pathlib import Path

import pytest

from app.const import APP_NAME
from app.update.model import (
    UPDATE_DATA_NAME,
)
from scripts.release import compatibility, github, package
from scripts.release import declaration as declarations
from scripts.release import git as git_tools
from scripts.release.manifest import build_manifest

from .helpers import (
    make_release_assets,
    project_source,
)


def test_manifest_uses_highest_published_ancestor_bridges(release_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git = git_tools.run_git
    project = release_repo / "pyproject.toml"
    published: dict[str, str] = {}

    def tag_version(version: str, minimum: str, protocol: int) -> argparse.Namespace:
        source = project_source(version, minimum, protocol) if minimum else f'[project]\nversion = "{version}"\n'
        project.write_text(source, encoding="utf-8")
        git("add", "pyproject.toml")
        git("commit", "-m", version)
        git("tag", "-a", f"v{version}", "-m", version)
        return argparse.Namespace(
            assets_dir=release_repo,
            output=release_repo / "update-manifest.json",
            tag=f"v{version}",
            commit=git("rev-parse", "HEAD"),
        )

    def gh(*args: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        tag = args[2]
        if tag == "v0.3.11" or tag not in published:
            return subprocess.CompletedProcess(args, 1, "", "release not found")
        manifest = published[tag]
        if args[1] == "download":
            return subprocess.CompletedProcess(args, 0, manifest, "")
        assets: list[dict[str, object]] = [
            dict(asset, state="uploaded") for asset in json.loads(manifest)["assets"].values()
        ]
        assets.append({"name": "update-manifest.json", "state": "uploaded", "size": len(manifest)})
        metadata = {"tagName": tag, "isDraft": False, "isPrerelease": False, "assets": assets}
        return subprocess.CompletedProcess(args, 0, json.dumps(metadata), "")

    monkeypatch.setattr(github, "run_gh", gh)
    tag_version("0.3.9", "0.2.0", 1)
    first = tag_version("0.3.10", "0.2.0", 1)
    make_release_assets(release_repo, first.commit)
    build_manifest(first)
    published[first.tag] = first.output.read_text("utf-8")
    assert json.loads(published[first.tag])["updater_protocol"] == declarations.read_required_updater_protocol() == 1
    assert json.loads(published[first.tag])["compatible_releases"] == []

    tag_version("0.3.11", "0.2.0", 1)
    tag_version("0.3.12", "", 1)
    tag_version("0.3.13", "0.3.10", 2)
    second = tag_version("0.4.0", "0.3.10", 2)
    make_release_assets(release_repo, second.commit)
    build_manifest(second)
    published[second.tag] = second.output.read_text("utf-8")
    latest = tag_version("0.5.0", "0.4.0", 2)
    latest_source = project.read_text("utf-8")
    make_release_assets(release_repo, latest.commit)
    tag_version("0.4.1", "0.3.10", 2)  # Descendant of the release tag, not a candidate.
    project.write_text(latest_source, encoding="utf-8")
    build_manifest(latest)
    manifest = json.loads(latest.output.read_text("utf-8"))
    assert manifest["update_data"]["name"] == UPDATE_DATA_NAME
    assert manifest["min_upgrade_version"] == "0.4.0"
    assert manifest["updater_protocol"] == 2
    assert manifest["compatible_releases"] == [
        {"version": "0.4.0", "min_upgrade_version": "0.3.10"},
        {"version": "0.3.10", "min_upgrade_version": "0.2.0"},
    ]
    published[first.tag] = json.dumps(json.loads(published[first.tag]) | {"commit": "invalid"})
    with pytest.raises(RuntimeError, match="Broken upgrade chain"):
        build_manifest(latest)
    latest.commit = first.commit
    with pytest.raises(ValueError, match="commit does not match tag"):
        build_manifest(latest)


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("release", "isDraft", True),
        ("release", "isPrerelease", True),
        ("release", "tagName", "v0.3.1"),
        ("release", "assets", []),
        ("manifest", "tag", "v0.3.1"),
        ("manifest", "commit", "b" * 40),
        ("manifest", "min_upgrade_version", "0.2.1"),
        ("manifest", "updater_protocol", 2),
        ("manifest", "schema_version", 2),
        ("manifest", "assets", {}),
        ("package", "size", 11),
        ("package", "name", "wrong.zip"),
        ("package", "state", "new"),
        ("package", "digest", "sha256:" + "b" * 64),
    ],
)
def test_reject_unusable_bridge(
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    field: str,
    value: object,
) -> None:
    candidate = declarations.UpdateDeclaration(
        version="0.3.0", min_upgrade_version="0.2.0", required_updater_protocol=1
    )
    assets = {
        key: {"name": f"{APP_NAME}-v0.3.0-{key}{suffix}", "size": 10, "sha256": "a" * 64}
        for key, suffix in package.PLATFORM_SUFFIXES.items()
    }
    manifest: dict[str, object] = {
        "schema_version": 1,
        "version": "0.3.0",
        "min_upgrade_version": "0.2.0",
        "compatible_releases": [],
        "tag": "v0.3.0",
        "commit": "a" * 40,
        "updater_protocol": 1,
        "assets": assets,
    }
    remote: list[dict[str, object]] = [{**asset, "state": "uploaded"} for asset in assets.values()]
    remote.append({"name": "update-manifest.json", "state": "uploaded", "size": 1000})
    metadata: dict[str, object] = {
        "isDraft": False,
        "isPrerelease": False,
        "tagName": "v0.3.0",
        "assets": remote,
    }
    monkeypatch.setattr(github, "read_release", lambda _tag, **_kwargs: metadata)
    monkeypatch.setattr(git_tools, "tag_commit", lambda _tag, **_kwargs: "a" * 40)

    def download(*args: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, json.dumps(manifest), "")

    monkeypatch.setattr(github, "run_gh", download)
    assert compatibility.bridge_available(candidate)
    targets: dict[str, dict[str, object]] = {"release": metadata, "manifest": manifest, "package": remote[1]}
    targets[section][field] = value
    assert not compatibility.bridge_available(candidate)
