import argparse
import json
import subprocess
import time
from collections import defaultdict
from pathlib import Path

import pytest

from app.update.model import (
    UPDATE_DATA_NAME,
    ReleaseCompatibility,
    UpdateManifest,
)
from scripts.release import declaration as declarations
from scripts.release import git as git_tools
from scripts.release import github, publish
from scripts.release.update_data import generate_update_data

from .helpers import (
    make_release_assets,
)


def remote_asset(asset: publish.ReleaseAsset) -> dict[str, object]:
    return {
        "name": asset.path.name,
        "size": asset.size,
        "digest": asset.digest,
        "state": "uploaded",
    }


@pytest.fixture(autouse=True)
def release_assets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[publish.ReleaseAsset]:
    declaration = declarations.UpdateDeclaration(
        version="0.4.0", min_upgrade_version="0.3.0", required_updater_protocol=2
    )
    monkeypatch.setattr(declarations, "read_declaration", lambda: declaration)
    bridge = ReleaseCompatibility(version="0.3.14", min_upgrade_version="0.2.0")
    return make_release_assets(tmp_path, bridges=(bridge,))


@pytest.mark.parametrize("case", ["commit", "updater_protocol", "min_upgrade_version", "chain"])
def test_publish_rechecks_release_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    monkeypatch.setattr(git_tools, "tag_commit", lambda _: "b" * 40 if case == "commit" else "a" * 40)
    monkeypatch.setattr(publish, "prepare_draft_release", lambda _: pytest.fail("Unexpected remote modification"))
    path = tmp_path / "update-manifest.json"
    data = json.loads(path.read_bytes())
    if case == "chain":
        data["compatible_releases"] = []
    if case == "updater_protocol":
        data[case] = 1
    if case == "min_upgrade_version":
        data[case] = "0.3.1"
    path.write_text(json.dumps(data), encoding="utf-8")
    expected = {"commit": "commit does not match tag", "chain": "Broken upgrade chain"}
    with pytest.raises(ValueError, match=expected.get(case, "does not match update declaration")):
        publish.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=data["tag"]))


def test_publish_rejects_changed_container_before_creating_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    container = tmp_path / UPDATE_DATA_NAME
    container.write_bytes(bytes(container.stat().st_size))
    monkeypatch.setattr(publish, "prepare_draft_release", lambda _: pytest.fail("Unexpected remote modification"))
    with pytest.raises(ValueError, match="does not match manifest"):
        publish.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=f"v{declarations.read_project_version()}"))


def test_publish_rejects_index_from_another_release_before_creating_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "update-manifest.json"
    manifest = json.loads(path.read_text("utf-8"))
    manifest["commit"] = "c" * 40
    path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(publish, "prepare_draft_release", lambda _: pytest.fail("Unexpected remote modification"))
    with pytest.raises(ValueError, match="Invalid update data index") as error:
        publish.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=f"v{declarations.read_project_version()}"))
    assert error.value.__cause__ is None


@pytest.mark.parametrize("extra_platform", [False, True], ids=["missing", "extra"])
def test_publish_rejects_mismatched_index_platforms_before_creating_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_platform: bool
) -> None:
    path = tmp_path / "update-manifest.json"
    manifest = UpdateManifest.model_validate_json(path.read_bytes())
    archives = {platform: tmp_path / asset.name for platform, asset in manifest.assets.items()}
    if extra_platform:
        archives["linux-arm64"] = archives["linux-x86_64"]
    else:
        del archives["linux-x86_64"]
    manifest.update_data = generate_update_data(manifest, archives, output_dir=tmp_path)
    path.write_text(manifest.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(publish, "prepare_draft_release", lambda _: pytest.fail("Unexpected remote modification"))
    with pytest.raises(ValueError, match="Update data platforms do not match release assets"):
        publish.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=manifest.tag))


@pytest.mark.parametrize("conflict", [{"digest": "sha256:" + "0" * 64}, {"size": 0}, {"state": "starter"}])
def test_upload_never_replaces_conflicting_asset(
    monkeypatch: pytest.MonkeyPatch, release_assets: list[publish.ReleaseAsset], conflict: dict[str, object]
) -> None:
    asset = release_assets[0]
    remote = remote_asset(asset) | conflict
    monkeypatch.setattr(github, "read_release", lambda _: {"isDraft": True, "assets": [remote]})
    monkeypatch.setattr(github, "run_gh", lambda *_a, **_kw: pytest.fail("Unexpected GitHub edit"))
    monkeypatch.setattr(publish, "upload_release_asset_data", lambda *_a: pytest.fail("Unexpected upload"))
    with pytest.raises(RuntimeError, match="Conflicting release asset"):
        publish.upload_release_asset("v0.4.0", asset)


@pytest.mark.parametrize("published_before_upload", [True, False], ids=["before", "after"])
def test_upload_rejects_published_release(
    monkeypatch: pytest.MonkeyPatch, release_assets: list[publish.ReleaseAsset], published_before_upload: bool
) -> None:
    asset = release_assets[0]
    uploaded: list[dict[str, object]] = []

    def read_release(_tag: str) -> dict[str, object]:
        return {"isDraft": not published_before_upload and not uploaded, "assets": uploaded}

    def upload(_release: dict[str, object], item: publish.ReleaseAsset) -> None:
        uploaded.append(remote_asset(item))

    monkeypatch.setattr(github, "read_release", read_release)
    monkeypatch.setattr(publish, "upload_release_asset_data", upload)
    monkeypatch.setattr(github, "run_gh", lambda *_a, **_kw: pytest.fail("Unexpected GitHub edit"))
    with pytest.raises(RuntimeError, match="published"):
        publish.upload_release_asset("v0.4.0", asset)
    assert uploaded == ([] if published_before_upload else [remote_asset(asset)])


def test_final_verification_requires_draft_even_when_all_assets_match(
    monkeypatch: pytest.MonkeyPatch, release_assets: list[publish.ReleaseAsset]
) -> None:
    uploaded = [remote_asset(asset) for asset in release_assets]
    monkeypatch.setattr(github, "read_release", lambda _: {"isDraft": False, "assets": uploaded})
    with pytest.raises(RuntimeError, match="published"):
        publish.verify_release_assets("v0.4.0", release_assets)


def test_publish_release_retries_timeout_and_resumes_verified_assets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release_assets: list[publish.ReleaseAsset],
) -> None:
    assets = release_assets
    manifest = next(asset for asset in assets if asset.path.name == "update-manifest.json")
    windows = next(asset for asset in assets if asset.path.suffix == ".zip")
    remote_assets = {manifest.path.name: remote_asset(manifest)}
    attempts: defaultdict[str, int] = defaultdict(int)
    state = {"published": False}

    def fake_run_gh(
        *arguments: str,
        check: bool = True,
        capture_output: bool = False,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del check, capture_output, timeout
        if arguments[:2] == ("release", "view"):
            payload = {"isDraft": not state["published"], "assets": list(remote_assets.values())}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")
        if arguments[:2] == ("release", "edit"):
            assert all(asset.path.name in remote_assets for asset in assets)
            state["published"] = True
            return subprocess.CompletedProcess(arguments, 0, "", "")
        raise AssertionError(f"Unexpected GitHub CLI call: {arguments}")

    def fake_upload(_release: dict[str, object], asset: publish.ReleaseAsset) -> None:
        attempts[asset.path.name] += 1
        if asset == windows and attempts[asset.path.name] == 1:
            raise subprocess.TimeoutExpired(["curl"], publish.UPLOAD_TIMEOUT_SECONDS)
        remote_assets[asset.path.name] = remote_asset(asset)
        if asset.path.name == UPDATE_DATA_NAME:
            # The server accepted this upload before the response timed out.
            raise subprocess.TimeoutExpired(["curl"], publish.UPLOAD_TIMEOUT_SECONDS)

    monkeypatch.setattr(github, "run_gh", fake_run_gh)
    monkeypatch.setattr(git_tools, "tag_commit", lambda _: "a" * 40)
    monkeypatch.setattr(publish, "upload_release_asset_data", fake_upload)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    publish.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=f"v{declarations.read_project_version()}"))

    assert attempts[windows.path.name] == 2
    assert attempts[manifest.path.name] == 0
    assert attempts[UPDATE_DATA_NAME] == 1
    assert state["published"] is True


def test_publish_release_does_not_publish_after_upload_retries_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = {"published": False}

    def fake_run_gh(
        *arguments: str,
        check: bool = True,
        capture_output: bool = False,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        del check, capture_output, timeout
        if arguments[:2] == ("release", "view"):
            return subprocess.CompletedProcess(arguments, 0, json.dumps({"isDraft": True, "assets": []}), "")
        if arguments[:2] == ("release", "edit"):
            state["published"] = True
            return subprocess.CompletedProcess(arguments, 0, "", "")
        raise AssertionError(f"Unexpected GitHub CLI call: {arguments}")

    def fake_upload(_release: dict[str, object], _asset: publish.ReleaseAsset) -> None:
        raise subprocess.TimeoutExpired(["curl"], publish.UPLOAD_TIMEOUT_SECONDS)

    monkeypatch.setattr(github, "run_gh", fake_run_gh)
    monkeypatch.setattr(git_tools, "tag_commit", lambda _: "a" * 40)
    monkeypatch.setattr(publish, "upload_release_asset_data", fake_upload)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError, match="upload exhausted retries"):
        publish.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=f"v{declarations.read_project_version()}"))

    assert state["published"] is False
