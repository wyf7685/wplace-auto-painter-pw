import argparse
import hashlib
import io
import json
import subprocess
import tarfile
import zipfile
from collections import defaultdict
from pathlib import Path

import pytest

from scripts import release


@pytest.mark.parametrize("suffix", [".zip", ".tar.gz"])
@pytest.mark.parametrize("case", ["valid", "corrupt", "wrong-size"])
def test_verify_archived_helper(tmp_path: Path, suffix: str, case: str) -> None:
    path = tmp_path / f"app{suffix}"
    digest = hashlib.sha256(b"exe").hexdigest()
    spec = {"size": 4 if case == "wrong-size" else 3, "sha256": digest}
    assets = f"{release.APP_NAME}/_internal/app/assets"
    helper = f"{assets}/updater/{release.UPDATER_NAME}"
    metadata = f"{assets}/build_info.json"
    data = json.dumps({"update_helper": spec}).encode()
    content = b"bad" if case == "corrupt" else b"exe"
    if suffix == ".zip":
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(metadata, data)
            archive.writestr(f"{helper}.exe", content)
    else:
        with tarfile.open(path, "w:gz") as archive:
            for name, payload in [(helper, content), (metadata, data)]:
                member = tarfile.TarInfo(name)
                member.size = len(payload)
                member.mode = 0o755 if name == helper else 0o644
                archive.addfile(member, io.BytesIO(payload))
    if case == "valid":
        assert release._verify_archived_helper(path).sha256 == digest
    else:
        with pytest.raises(ValueError, match="does not match"):
            release._verify_archived_helper(path)


def test_reject_non_executable_linux_helper(tmp_path: Path) -> None:
    path = tmp_path / "app.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        member = tarfile.TarInfo(f"{release.APP_NAME}/_internal/app/assets/updater/{release.UPDATER_NAME}")
        member.size = 3
        member.mode = 0o644
        archive.addfile(member, io.BytesIO(b"exe"))
    with pytest.raises(ValueError, match="not executable"):
        release._verify_archived_helper(path)


def write_release_archive(path: Path, platform_key: str, marker: str = "release") -> None:
    executable = f"{release.APP_NAME}.exe" if platform_key.startswith("windows") else release.APP_NAME
    files = {
        executable: f"exe-{marker}".encode(),
        "package-manifest.json": b"{}\n",
        "_internal/runtime.txt": f"runtime-{marker}".encode(),
    }
    if path.suffix == ".zip":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in files.items():
                archive.writestr(f"{release.APP_NAME}/{name}", data)
        return
    with tarfile.open(path, "w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{release.APP_NAME}/{name}")
            info.size = len(data)
            info.mode = 0o755 if name == executable else 0o644
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))


def make_release_assets(root: Path) -> list[release.ReleaseAsset]:
    declaration = release.read_declaration()
    version = declaration.version
    archives = {
        platform: root / f"{release.APP_NAME}-v{version}-{platform}{suffix}"
        for platform, suffix in release.PLATFORM_SUFFIXES.items()
    }
    for platform, path in archives.items():
        write_release_archive(path, platform)
    manifest = release.UpdateManifest(
        schema_version=1,
        version=version,
        tag=f"v{version}",
        commit="a" * 40,
        min_upgrade_version=declaration.min_upgrade_version,
        updater_protocol=declaration.required_updater_protocol,
        compatible_releases=[],
        assets={
            platform: release.ReleaseAssetSpec(
                name=path.name, size=path.stat().st_size, sha256=release.sha256_file(path)
            )
            for platform, path in archives.items()
        },
        update_data=release.generate_update_data(version, "a" * 40, archives, output_dir=root),
    )
    root.joinpath("update-manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")
    return release.get_release_assets(root)


def remote_asset(asset: release.ReleaseAsset) -> dict[str, object]:
    return {
        "name": asset.path.name,
        "size": asset.size,
        "digest": asset.digest,
        "state": "uploaded",
    }


@pytest.mark.parametrize("case", ["commit", "updater_protocol", "min_upgrade_version", "chain"])
def test_publish_rechecks_release_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    declaration = release.UpdateDeclaration(version="0.4.0", min_upgrade_version="0.3.0", required_updater_protocol=2)
    monkeypatch.setattr(release, "read_declaration", lambda: declaration)
    monkeypatch.setattr(release, "tag_commit", lambda _: "b" * 40 if case == "commit" else "a" * 40)
    monkeypatch.setattr(release, "prepare_draft_release", lambda _: pytest.fail("Unexpected remote modification"))
    make_release_assets(tmp_path)
    path = tmp_path / "update-manifest.json"
    data = json.loads(path.read_bytes())
    if case != "chain":
        data["compatible_releases"] = [{"version": "0.3.4", "min_upgrade_version": "0.2.0"}]
    if case == "updater_protocol":
        data[case] = 1
    if case == "min_upgrade_version":
        data[case] = "0.3.1"
    path.write_text(json.dumps(data), encoding="utf-8")
    expected = {"commit": "commit does not match tag", "chain": "Broken upgrade chain"}
    with pytest.raises(ValueError, match=expected.get(case, "does not match update declaration")):
        release.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=data["tag"]))


def test_publish_rejects_changed_container_before_creating_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_release_assets(tmp_path)
    container = tmp_path / release.UPDATE_DATA_NAME
    container.write_bytes(bytes(container.stat().st_size))
    monkeypatch.setattr(release, "prepare_draft_release", lambda _: pytest.fail("Unexpected remote modification"))
    with pytest.raises(ValueError, match="does not match manifest"):
        release.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=f"v{release.read_project_version()}"))


def test_publish_rejects_index_from_another_release_before_creating_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_release_assets(tmp_path)
    path = tmp_path / "update-manifest.json"
    manifest = json.loads(path.read_text("utf-8"))
    manifest["commit"] = "c" * 40
    path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(release, "prepare_draft_release", lambda _: pytest.fail("Unexpected remote modification"))
    with pytest.raises(ValueError, match="Invalid update data index") as error:
        release.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=f"v{release.read_project_version()}"))
    assert error.value.__cause__ is None


@pytest.mark.parametrize("extra_platform", [False, True], ids=["missing", "extra"])
def test_publish_rejects_mismatched_index_platforms_before_creating_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_platform: bool
) -> None:
    make_release_assets(tmp_path)
    path = tmp_path / "update-manifest.json"
    manifest = release.UpdateManifest.model_validate_json(path.read_bytes())
    archives = {platform: tmp_path / asset.name for platform, asset in manifest.assets.items()}
    if extra_platform:
        archives["linux-arm64"] = archives["linux-x86_64"]
    else:
        del archives["linux-x86_64"]
    manifest.update_data = release.generate_update_data(
        manifest.version, manifest.commit, archives, output_dir=tmp_path
    )
    path.write_text(manifest.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(release, "prepare_draft_release", lambda _: pytest.fail("Unexpected remote modification"))
    with pytest.raises(ValueError, match="Update data platforms do not match release assets"):
        release.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=manifest.tag))


def test_publish_release_retries_timeout_and_resumes_verified_assets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assets = make_release_assets(tmp_path)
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

    def fake_upload(_release: dict[str, object], asset: release.ReleaseAsset) -> None:
        attempts[asset.path.name] += 1
        if asset == windows and attempts[asset.path.name] == 1:
            raise subprocess.TimeoutExpired(["curl"], release.UPLOAD_TIMEOUT_SECONDS)
        remote_assets[asset.path.name] = remote_asset(asset)

    monkeypatch.setattr(release, "run_gh", fake_run_gh)
    monkeypatch.setattr(release, "tag_commit", lambda _: "a" * 40)
    monkeypatch.setattr(release, "upload_release_asset_data", fake_upload)
    monkeypatch.setattr(release.time, "sleep", lambda _seconds: None)

    release.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=f"v{release.read_project_version()}"))

    assert attempts[windows.path.name] == 2
    assert attempts[manifest.path.name] == 0
    assert attempts[release.UPDATE_DATA_NAME] == 1
    assert state["published"] is True


def test_publish_release_does_not_publish_after_upload_retries_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_release_assets(tmp_path)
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

    def fake_upload(_release: dict[str, object], _asset: release.ReleaseAsset) -> None:
        raise subprocess.TimeoutExpired(["curl"], release.UPLOAD_TIMEOUT_SECONDS)

    monkeypatch.setattr(release, "run_gh", fake_run_gh)
    monkeypatch.setattr(release, "tag_commit", lambda _: "a" * 40)
    monkeypatch.setattr(release, "upload_release_asset_data", fake_upload)
    monkeypatch.setattr(release.time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError, match="upload exhausted retries"):
        release.publish_release(argparse.Namespace(assets_dir=tmp_path, tag=f"v{release.read_project_version()}"))

    assert state["published"] is False


def project_source(version: str, minimum: str, protocol: int) -> str:
    return (
        f'[project]\nversion = "{version}"\n'
        f'[tool.wplace.update]\nmin_upgrade_version = "{minimum}"\n'
        f"required_updater_protocol = {protocol}\n"
    )


@pytest.mark.parametrize(
    ("version", "minimum", "protocol"),
    [
        ("0.3.0", "0.2.0", 2),
        ("0.3.10", "0.2.0", 2),
        ("0.3.0", "0.2.1", 1),
        ("0.4.0", "0.2.0", 1),
        ("0.4.0", "0.3.0", 1),
        ("0.4.0", "0.2.9", 2),
        ("0.3.0", "0.3.1", 2),
        ("0.3.0", "0.2", 1),
        ("0.3.0rc1", "0.2.0", 1),
        ("0.3.0", "0.2.0", 0),
        ("0.3.0", "0.2.0", release.UPDATER_PROTOCOL + 1),
    ],
)
def test_invalid_upgrade_declarations(version: str, minimum: str, protocol: int) -> None:
    with pytest.raises(ValueError, match="UpdateDeclaration"):
        release.parse_declaration(project_source(version, minimum, protocol))


@pytest.mark.parametrize(
    ("source", "version", "error"),
    [
        (project_source("0.3.4", "0.1.0", 1), "0.3.4", "min_upgrade_version"),
        (project_source("0.4.0", "0.4.0", 2), "0.4.0", "min_upgrade_version"),
        (project_source("0.3.4", "0.2.0", 1) + 'version = "0.4.0"', "0.3.4", "Unknown .*version"),
    ],
)
def test_current_rules_do_not_reject_historical_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, version: str, error: str
) -> None:
    monkeypatch.setattr(release, "ROOT", tmp_path)
    (tmp_path / "pyproject.toml").write_text(source, encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        release.read_declaration()
    historical = release.parse_declaration(source)
    assert historical is not None
    assert historical.version == version


@pytest.mark.parametrize(("version", "minimum", "protocol"), [("0.3.0", "0.2.0", 1), ("0.4.0", "0.3.0", 2)])
def test_current_migration_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, minimum: str, protocol: int
) -> None:
    monkeypatch.setattr(release, "ROOT", tmp_path)
    (tmp_path / "pyproject.toml").write_text(project_source(version, minimum, protocol), encoding="utf-8")
    assert release.read_required_updater_protocol() == protocol


def test_check_declaration_reports_missing_minimum(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["release.py", "check-declaration"])
    source = '[project]\nversion = "0.3.0"\n[tool.wplace.update]\nrequired_updater_protocol = 1\n'
    (tmp_path / "pyproject.toml").write_text(source, encoding="utf-8")
    with pytest.raises(SystemExit, match="min_upgrade_version"):
        release.main()


def test_current_project_requires_explicit_protocol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(release, "ROOT", tmp_path)
    source = '[project]\nversion = "0.3.0"\n'
    project = tmp_path / "pyproject.toml"
    project.write_text(source, encoding="utf-8")
    with pytest.raises(ValueError, match=r"tool\.wplace\.update"):
        release.read_required_updater_protocol()
    source += '[tool.wplace.update]\nmin_upgrade_version = "0.2.0"\n'
    for extra in ("", "required_updater_protocol = true"):
        project.write_text(source + extra, encoding="utf-8")
        with pytest.raises(ValueError, match="required_updater_protocol"):
            release.read_required_updater_protocol()


def test_manifest_uses_highest_published_ancestor_bridges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(release, "ROOT", tmp_path)
    git = release.run_git
    git("init")
    git("config", "user.name", "Release Test")
    git("config", "user.email", "test@example.org")
    git("config", "commit.gpgsign", "false")
    git("config", "tag.gpgsign", "false")
    project = tmp_path / "pyproject.toml"
    published: dict[str, str] = {}

    def tag_version(version: str, minimum: str, protocol: int) -> argparse.Namespace:
        source = project_source(version, minimum, protocol) if minimum else f'[project]\nversion = "{version}"\n'
        project.write_text(source, encoding="utf-8")
        git("add", "pyproject.toml")
        git("commit", "-m", version)
        git("tag", "-a", f"v{version}", "-m", version)
        return argparse.Namespace(
            assets_dir=tmp_path,
            output=tmp_path / "update-manifest.json",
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

    monkeypatch.setattr(release, "run_gh", gh)
    tag_version("0.3.9", "0.2.0", 1)
    first = tag_version("0.3.10", "0.2.0", 1)
    make_release_assets(tmp_path)
    release.build_manifest(first)
    published[first.tag] = first.output.read_text("utf-8")
    assert json.loads(published[first.tag])["updater_protocol"] == release.read_required_updater_protocol() == 1
    assert json.loads(published[first.tag])["compatible_releases"] == []

    tag_version("0.3.11", "0.2.0", 1)
    tag_version("0.3.12", "", 1)
    tag_version("0.3.13", "0.3.10", 2)
    second = tag_version("0.4.0", "0.3.10", 2)
    make_release_assets(tmp_path)
    release.build_manifest(second)
    published[second.tag] = second.output.read_text("utf-8")
    latest = tag_version("0.5.0", "0.4.0", 2)
    latest_source = project.read_text("utf-8")
    make_release_assets(tmp_path)
    tag_version("0.4.1", "0.3.10", 2)  # Descendant of the release tag, not a candidate.
    project.write_text(latest_source, encoding="utf-8")
    release.build_manifest(latest)
    manifest = json.loads(latest.output.read_text("utf-8"))
    assert manifest["update_data"]["name"] == release.UPDATE_DATA_NAME
    assert manifest["min_upgrade_version"] == "0.4.0"
    assert manifest["updater_protocol"] == 2
    assert manifest["compatible_releases"] == [
        {"version": "0.4.0", "min_upgrade_version": "0.3.10"},
        {"version": "0.3.10", "min_upgrade_version": "0.2.0"},
    ]
    published[first.tag] = json.dumps(json.loads(published[first.tag]) | {"commit": "invalid"})
    with pytest.raises(RuntimeError, match="Broken upgrade chain"):
        release.build_manifest(latest)
    latest.commit = first.commit
    with pytest.raises(ValueError, match="commit does not match tag"):
        release.build_manifest(latest)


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
    candidate = release.UpdateDeclaration(version="0.3.0", min_upgrade_version="0.2.0", required_updater_protocol=1)
    assets = {
        key: {"name": f"{release.APP_NAME}-v0.3.0-{key}{suffix}", "size": 10, "sha256": "a" * 64}
        for key, suffix in release.PLATFORM_SUFFIXES.items()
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
    monkeypatch.setattr(release, "read_release", lambda _tag: metadata)
    monkeypatch.setattr(release, "tag_commit", lambda _tag: "a" * 40)

    def download(*args: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, json.dumps(manifest), "")

    monkeypatch.setattr(release, "run_gh", download)
    assert release.bridge_available(candidate)
    targets: dict[str, dict[str, object]] = {"release": metadata, "manifest": manifest, "package": remote[1]}
    targets[section][field] = value
    assert not release.bridge_available(candidate)
