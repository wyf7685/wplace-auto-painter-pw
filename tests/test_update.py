import json
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx2
import pytest
from packaging.version import Version

import app.config as config_module
import app.config_storage as storage
import app.update.service as service
from app.update.client import ReleaseClient, select_update_target, validate_target
from app.update.model import (
    MigrationPendingError,
    PackageManifest,
    UpdateError,
    UpdateManifest,
    UpdatePathError,
    UpdateProtocolError,
)
from app.update.service import UpdateService, _extract_archive, _proxy_from_config
from app.update_helper import UpdatePlan, apply_update
from app.version import BuildInfo

MANAGED_ENTRIES = ("wplace-auto-painter.exe", "_internal", "package-manifest.json")


@pytest.mark.parametrize("explicit", [False, True])
def test_update_socks_proxy(monkeypatch: pytest.MonkeyPatch, explicit: bool) -> None:
    proxy = "socks5://127.0.0.1:1080"
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:8888" if explicit else proxy)
    monkeypatch.setenv("no_proxy", "")
    with (
        patch("socket.create_connection", side_effect=ConnectionRefusedError) as connect,
        ReleaseClient(proxy=proxy if explicit else None)._client() as client,
        pytest.raises(httpx2.ConnectError),
    ):
        client.get("https://example.invalid/")
    assert connect.call_args.args[0] == ("127.0.0.1", 1080)


def test_update_client_never_retries_without_environment() -> None:
    with patch.object(httpx2, "Client", side_effect=ImportError) as factory, pytest.raises(ImportError):
        ReleaseClient()._client()
    factory.assert_called_once()


@pytest.mark.parametrize("split", [False, True], ids=["legacy-only", "split-files"])
def test_update_proxy_does_not_migrate_legacy_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, split: bool
) -> None:
    settings = tmp_path / "global.json"
    users = tmp_path / "users.json"
    for module in (config_module, storage):
        monkeypatch.setattr(module, "GLOBAL_CONFIG_FILE", settings)
        monkeypatch.setattr(module, "USERS_CONFIG_FILE", users)
    monkeypatch.setattr(config_module, "TEMPLATES_DIR", tmp_path / "templates")
    monkeypatch.setattr(config_module.GlobalConfig, "_cache", None)
    monkeypatch.setattr(config_module.UsersConfig, "_cache", None)

    proxy = "http://127.0.0.1:8080"
    user = {
        "identifier": "test",
        "credentials": {"token": "test"},
        "template": {"file_id": "legacy", "coords": {"tlx": 1, "tly": 2, "pxx": 3, "pxy": 4}},
    }
    files = {tmp_path / "config.json": json.dumps({"proxy": "http://legacy:8080", "users": [user]})}
    if split:
        files[settings] = json.dumps({"proxy": proxy})
        files[users] = json.dumps({"users": [user]})
    for path, content in files.items():
        path.write_text(content, encoding="utf-8")

    assert _proxy_from_config() == (proxy if split else None)
    assert set(tmp_path.iterdir()) == set(files)
    for path, content in files.items():
        assert path.read_text(encoding="utf-8") == content


def write_package(root: Path, marker: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    root.joinpath("wplace-auto-painter.exe").write_text(f"exe-{marker}", encoding="utf-8")
    root.joinpath("_internal").mkdir()
    root.joinpath("_internal", "runtime.txt").write_text(marker, encoding="utf-8")
    root.joinpath("package-manifest.json").write_text(f"manifest-{marker}", encoding="utf-8")


def make_plan(root: Path) -> UpdatePlan:
    install_dir = root / "install"
    update_root = install_dir / "data" / "updates" / "transaction"
    staging_dir = update_root / "staging" / "wplace-auto-painter"
    write_package(install_dir, "old")
    write_package(staging_dir, "new")
    install_dir.joinpath("data").mkdir(parents=True, exist_ok=True)
    install_dir.joinpath("data", "config.json").write_text("preserved", encoding="utf-8")
    return UpdatePlan(
        parent_pid=1,
        install_dir=install_dir,
        staging_dir=staging_dir,
        backup_dir=update_root / "backup",
        executable="wplace-auto-painter.exe",
        ready_file=update_root / "ready",
        log_file=install_dir / "data" / "updates" / "updater.log",
        old_managed_entries=MANAGED_ENTRIES,
        new_managed_entries=MANAGED_ENTRIES,
        readiness_timeout=1.0,
    )


def test_package_manifest_rejects_user_data_as_managed_entry() -> None:
    with pytest.raises(ValueError, match="Unsafe managed entry"):
        PackageManifest(
            schema_version=1,
            version="1.0.0",
            tag="v1.0.0",
            commit="a" * 40,
            updater_protocol=1,
            executable="wplace-auto-painter.exe",
            managed_entries=["wplace-auto-painter.exe", "data"],
        )


def test_archive_extraction_rejects_parent_directory_escape() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "update.zip"
        with zipfile.ZipFile(archive, "w") as file:
            file.writestr("../escaped.txt", "unsafe")

        with pytest.raises(UpdateError), patch("app.update.service.MAX_EXPANSION_RATIO", 100):
            _extract_archive(archive, root / "staging", archive.stat().st_size)
        assert not root.joinpath("escaped.txt").exists()


def test_helper_success_replaces_managed_entries_and_preserves_data() -> None:
    with tempfile.TemporaryDirectory() as directory:
        plan = make_plan(Path(directory))
        process = MagicMock()

        def mark_ready(*_args: object) -> None:
            plan.ready_file.write_text("ready", encoding="utf-8")

        with (
            patch("app.update_helper.wait_for_process_exit"),
            patch("app.update_helper._launch", return_value=process),
            patch("app.update_helper._wait_until_ready", side_effect=mark_ready),
        ):
            apply_update(plan)

        assert plan.install_dir.joinpath("wplace-auto-painter.exe").read_text(encoding="utf-8") == "exe-new"
        assert plan.install_dir.joinpath("_internal", "runtime.txt").read_text(encoding="utf-8") == "new"
        assert plan.install_dir.joinpath("data", "config.json").read_text(encoding="utf-8") == "preserved"
        assert not plan.backup_dir.exists()


def test_helper_failed_new_version_restores_old_package() -> None:
    with tempfile.TemporaryDirectory() as directory:
        plan = make_plan(Path(directory))
        process = MagicMock()
        with (
            patch("app.update_helper.wait_for_process_exit"),
            patch("app.update_helper._launch", return_value=process) as launch,
            patch("app.update_helper._wait_until_ready", side_effect=RuntimeError("startup failed")),
            patch("app.update_helper._terminate"),
            pytest.raises(RuntimeError),
        ):
            apply_update(plan)

        assert plan.install_dir.joinpath("wplace-auto-painter.exe").read_text(encoding="utf-8") == "exe-old"
        assert plan.install_dir.joinpath("_internal", "runtime.txt").read_text(encoding="utf-8") == "old"
        assert plan.install_dir.joinpath("data", "config.json").read_text(encoding="utf-8") == "preserved"
        assert launch.call_count == 2


def test_release_client_selects_newer_platform_asset() -> None:
    archive_name = "wplace-auto-painter-v1.1.0-windows-x86_64.zip"
    manifest = {
        "schema_version": 1,
        "version": "1.1.0",
        "min_upgrade_version": "1.0.0",
        "compatible_releases": [],
        "tag": "v1.1.0",
        "commit": "b" * 40,
        "updater_protocol": 1,
        "assets": {
            "windows-x86_64": {
                "name": archive_name,
                "size": 123,
                "sha256": "c" * 64,
            }
        },
    }

    def handle_request(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/releases/latest"):
            return httpx2.Response(
                200,
                json={
                    "tag_name": "v1.1.0",
                    "html_url": "https://github.test/releases/v1.1.0",
                    "body": "## Highlights\n\n- Faster updates",
                    "draft": False,
                    "prerelease": False,
                    "assets": [
                        {
                            "name": "update-manifest.json",
                            "browser_download_url": "https://downloads.test/update-manifest.json",
                            "size": 100,
                            "state": "uploaded",
                        },
                        {
                            "name": archive_name,
                            "browser_download_url": f"https://downloads.test/{archive_name}",
                            "size": 123,
                            "state": "uploaded",
                        },
                    ],
                },
            )
        return httpx2.Response(200, json=manifest)

    http_client = httpx2.Client(transport=httpx2.MockTransport(handle_request))
    release_client = ReleaseClient()
    local = BuildInfo("1.0.0", "v1.0.0", "a" * 40, 1)
    with (
        patch.object(release_client, "_client", return_value=http_client),
        patch("app.update.client.current_platform_key", return_value="windows-x86_64"),
    ):
        update = release_client.check(local)

    assert update is not None
    assert update.manifest.version == "1.1.0"
    assert update.asset.name == archive_name
    assert update.release_notes == "## Highlights\n\n- Faster updates"


def _manifest(version: str, minimum: str, *bridges: tuple[str, str], protocol: int = 2) -> UpdateManifest:
    return UpdateManifest.model_validate(
        {
            "schema_version": 1,
            "version": version,
            "tag": f"v{version}",
            "min_upgrade_version": minimum,
            "compatible_releases": [{"version": v, "min_upgrade_version": m} for v, m in bridges],
            "commit": "a" * 40,
            "updater_protocol": protocol,
            "assets": {"linux-x86_64": {"name": f"{version}.zip", "size": 12, "sha256": "a" * 64}},
        }
    )


def test_update_chain_selects_highest_reachable_release() -> None:
    latest = _manifest("0.6.2", "0.5.0", ("0.5.3", "0.3.0"), ("0.3.8", "0.2.0"))
    for local, expected in [("0.2.7", "0.3.8"), ("0.3.0", "0.5.3"), ("0.5.0", "0.6.2")]:
        target = select_update_target(Version(local), latest)
        assert target is not None
        assert target.version == expected
    assert select_update_target(Version("0.6.2"), latest) is None
    assert select_update_target(Version("0.7.0"), latest) is None
    with pytest.raises(UpdatePathError):
        select_update_target(Version("0.1.0"), latest)


@pytest.mark.parametrize("bridge", [("0.2.9", "0.2.0"), ("0.4.0", "0.2.0"), ("0.3.2", "0.3.0")])
def test_update_chain_rejects_gaps_cycles_and_non_extending_bridges(bridge: tuple[str, str]) -> None:
    with pytest.raises(ValueError, match="Invalid upgrade chain"):
        _manifest("0.4.0", "0.3.0", bridge)


@pytest.mark.parametrize("mismatch", [False, True])
def test_release_client_resolves_and_rechecks_bridge(mismatch: bool) -> None:
    latest = _manifest("0.6.0", "0.5.0", ("0.5.3", "0.3.0"), protocol=3)
    bridge = _manifest("0.5.3", "0.3.1" if mismatch else "0.3.0")

    def handle(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path.endswith(".json"):
            return httpx2.Response(200, json=(latest if path == "/0.6.0.json" else bridge).model_dump())
        assert path.endswith(("/releases/latest", "/releases/tags/v0.5.3"))
        version = latest.version if path.endswith("latest") else bridge.version
        return httpx2.Response(
            200,
            json={
                "tag_name": f"v{version}",
                "html_url": f"https://example.test/v{version}",
                "body": f"Notes for {version}",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": name,
                        "browser_download_url": f"https://example.test/{version}.{suffix}",
                        "state": "uploaded",
                        "size": 12,
                    }
                    for name, suffix in [("update-manifest.json", "json"), (f"{version}.zip", "zip")]
                ],
            },
        )

    client = ReleaseClient()
    local = BuildInfo("0.3.0", "v0.3.0", None, 2)
    with (
        patch.object(client, "_client", return_value=httpx2.Client(transport=httpx2.MockTransport(handle))),
        patch("app.update.client.current_platform_key", return_value="linux-x86_64"),
    ):
        if mismatch:
            with pytest.raises(UpdateError, match="upgrade index"):
                client.check(local)
            return
        info = client.check(local)
    assert info is not None
    assert info.latest_version == "0.6.0"
    assert info.asset_url == "https://example.test/0.5.3.zip"
    assert info.release_notes == "Notes for 0.5.3"


def test_install_blocks_protocol_and_migration_before_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    local = BuildInfo("0.3.0", "v0.3.0", None, 2)
    latest = _manifest("0.4.0", "0.3.0")
    with pytest.raises(UpdateProtocolError):
        validate_target(BuildInfo("0.3.0", "v0.3.0", None, 1), latest)
    with pytest.raises(UpdatePathError):
        validate_target(BuildInfo("0.2.7", "v0.2.7", None, 2), latest)
    monkeypatch.setattr(service, "IS_FROZEN", True)
    monkeypatch.setattr(service, "get_build_info", lambda: local)
    monkeypatch.setattr(service, "migration_complete", lambda: False)
    monkeypatch.setattr(service, "assets", MagicMock(update_helper=Path("missing-helper")))
    monkeypatch.setattr(service, "_proxy_from_config", lambda: None)
    updater = UpdateService()
    prepared = MagicMock()
    prepared.info.manifest = latest
    with pytest.raises(MigrationPendingError):
        updater.launch_helper(prepared)
    prepared.info.manifest = _manifest("0.3.8", "0.2.0", protocol=1)
    with pytest.raises(UpdateError, match="helper is missing"):
        updater.launch_helper(prepared)
