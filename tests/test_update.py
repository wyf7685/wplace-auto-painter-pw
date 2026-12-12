import json
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx2
import pytest

import app.config as config_module
import app.config_storage as storage
from app.update.client import ReleaseClient
from app.update.model import PackageManifest, UpdateError
from app.update.service import _extract_archive, _proxy_from_config
from app.update_helper import UpdatePlan, apply_update
from app.version import BuildInfo

MANAGED_ENTRIES = ("wplace-auto-painter.exe", "_internal", "package-manifest.json")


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
