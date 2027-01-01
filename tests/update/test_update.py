import hashlib
import io
import json
import sys
import tarfile
import tempfile
import threading
import zipfile
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from packaging.version import Version

import app.config.model as config_module
import app.config.storage as storage
import app.update.service as service
import app.update_helper as helper_module
from app.const import REPOSITORY_API_URL
from app.proxy import proxy_url
from app.update import DownloadPhase, UpdateCancelled, cancellation_scope, checkpoint, safe_update_exception
from app.update.archive import _copy_bounded, extract_archive
from app.update.compatibility import select_update_target, validate_target
from app.update.errors import UpdateError, UpdateErrorCode
from app.update.model import PackageManifest, UpdateInfo, UpdateManifest, expected_executable_name
from app.update.release import (
    MAX_METADATA_BYTES,
    ReleaseRequest,
    check_release,
    release_notes,
    release_published,
    validate_url,
)
from app.update.service import UpdateService
from app.update_helper import UpdatePlan, apply_update, wait_for_process_exit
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

    assert proxy_url(config_module.GlobalConfig.load().proxy) == (proxy if split else None)
    assert set(tmp_path.iterdir()) == set(files)
    for path, content in files.items():
        assert path.read_text(encoding="utf-8") == content


def write_package(root: Path, marker: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    root.joinpath("wplace-auto-painter.exe").write_text(f"exe-{marker}", encoding="utf-8")
    root.joinpath("_internal").mkdir()
    root.joinpath("_internal", "runtime.txt").write_text(marker, encoding="utf-8")
    assets = root / "_internal" / "app" / "assets"
    (assets / "updater").mkdir(parents=True)
    (assets / "updater" / "helper").write_bytes(marker.encode())
    metadata = {"size": len(marker), "sha256": hashlib.sha256(marker.encode()).hexdigest()}
    (assets / "build_info.json").write_text(json.dumps({"update_helper": metadata}), encoding="utf-8")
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


@pytest.mark.parametrize("entry", ["data", "Data", "LOGS", "CON", "trailing."])
def test_package_manifest_rejects_unsafe_managed_entry(entry: str) -> None:
    with pytest.raises(ValueError, match="Unsafe managed entry"):
        PackageManifest(
            schema_version=1,
            version="1.0.0",
            tag="v1.0.0",
            commit="a" * 40,
            updater_protocol=1,
            executable="wplace-auto-painter.exe",
            managed_entries=["wplace-auto-painter.exe", entry],
        )


def test_archive_extraction_rejects_parent_directory_escape() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "update.zip"
        with zipfile.ZipFile(archive, "w") as file:
            file.writestr("../escaped.txt", "unsafe")

        with pytest.raises(UpdateError), patch("app.update.archive.MAX_EXPANSION_RATIO", 100):
            extract_archive(archive, root / "staging", archive.stat().st_size)
        assert not root.joinpath("escaped.txt").exists()


def test_archive_extraction_rejects_ntfs_stream_member(tmp_path: Path) -> None:
    archive = tmp_path / "ads.zip"
    with zipfile.ZipFile(archive, "w") as file:
        file.writestr("wplace-auto-painter/file.txt:hidden", b"payload")
    with pytest.raises(UpdateError) as error:
        extract_archive(archive, tmp_path / "out", archive.stat().st_size)
    assert error.value.code is UpdateErrorCode.ARCHIVE_INVALID


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_tar_rejects_special_members(tmp_path: Path, kind: bytes) -> None:
    path = tmp_path / "app.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        member = tarfile.TarInfo("app/file")
        member.type = kind
        member.linkname = "../outside"
        archive.addfile(member)
    with pytest.raises(UpdateError) as error:
        extract_archive(path, tmp_path / "out", path.stat().st_size)
    assert error.value.code is UpdateErrorCode.ARCHIVE_INVALID
    assert not (tmp_path / "out/app/file").exists()


def test_copy_bounded_rejects_stream_beyond_byte_budget() -> None:
    with pytest.raises(UpdateError) as error:
        _copy_bounded(io.BytesIO(b"A" * 4096), io.BytesIO(), written=0, maximum=512)
    assert error.value.code is UpdateErrorCode.ARCHIVE_INVALID


def test_helper_success_replaces_managed_entries_and_preserves_data() -> None:
    with tempfile.TemporaryDirectory() as directory:
        plan = make_plan(Path(directory))
        process = MagicMock()

        def mark_ready(*_args: object) -> MagicMock:
            plan.ready_file.write_text("ready\n", encoding="utf-8")
            return process

        with (
            patch("app.update_helper.wait_for_process_exit"),
            patch("app.update_helper._launch", side_effect=mark_ready),
        ):
            apply_update(plan)

        assert plan.install_dir.joinpath("wplace-auto-painter.exe").read_text(encoding="utf-8") == "exe-new"
        assert plan.install_dir.joinpath("_internal", "runtime.txt").read_text(encoding="utf-8") == "new"
        assets = plan.install_dir / "_internal" / "app" / "assets"
        assert (assets / "updater" / "helper").read_bytes() == b"new"
        assert (
            json.loads((assets / "build_info.json").read_bytes())["update_helper"]["sha256"]
            == hashlib.sha256(b"new").hexdigest()
        )
        assert plan.install_dir.joinpath("data", "config.json").read_text(encoding="utf-8") == "preserved"
        assert not plan.backup_dir.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process handles")
@pytest.mark.parametrize("error", [5, 87])
def test_parent_wait_only_accepts_missing_windows_process(error: int) -> None:
    with patch("ctypes.WinDLL") as kernel, patch("ctypes.get_last_error", return_value=error):
        kernel.return_value.OpenProcess.return_value = None
        if error == 5:
            with pytest.raises(PermissionError):
                wait_for_process_exit(123, 1)
        else:
            wait_for_process_exit(123, 1)
        kernel.return_value.WaitForSingleObject.assert_not_called()


@pytest.mark.parametrize("logging_fails", [False, True])
def test_helper_failed_new_version_restores_old_package(logging_fails: bool) -> None:
    with tempfile.TemporaryDirectory() as directory:
        plan = make_plan(Path(directory))
        if logging_fails:
            plan.log_file.mkdir()
        (plan.ready_file.parent / "app.zip").write_bytes(b"archive")
        process = MagicMock(returncode=1)
        process.poll.return_value = process.returncode
        with (
            patch("app.update_helper.wait_for_process_exit"),
            patch("app.update_helper._launch", return_value=process) as launch,
            patch("app.update_helper._terminate", side_effect=ProcessLookupError),
            pytest.raises(RuntimeError, match="exited with code 1"),
        ):
            apply_update(plan)

        assert not plan.ready_file.parent.exists()

        assert plan.install_dir.joinpath("wplace-auto-painter.exe").read_text(encoding="utf-8") == "exe-old"
        assert plan.install_dir.joinpath("_internal", "runtime.txt").read_text(encoding="utf-8") == "old"
        assets = plan.install_dir / "_internal" / "app" / "assets"
        assert (assets / "updater" / "helper").read_bytes() == b"old"
        assert (
            json.loads((assets / "build_info.json").read_bytes())["update_helper"]["sha256"]
            == hashlib.sha256(b"old").hexdigest()
        )
        assert plan.install_dir.joinpath("data", "config.json").read_text(encoding="utf-8") == "preserved"
        assert launch.call_count == 2


@pytest.mark.parametrize(
    ("stage", "message"),
    [
        ("preflight", "Staged package entry is missing"),
        ("activation", "activation failed"),
        ("launch", "cannot launch"),
        ("timeout", "no marker"),
    ],
)
def test_helper_restarts_previous_installation_and_releases_transaction(
    tmp_path: Path, stage: str, message: str
) -> None:
    plan = make_plan(tmp_path)
    (plan.ready_file.parent / "app.zip").write_bytes(b"archive")
    if stage == "preflight":
        (plan.staging_dir / plan.executable).unlink()
    move = helper_module.move_path

    def move_entry(source: Path, destination: Path) -> None:
        if stage == "activation" and source == plan.staging_dir / "_internal":
            raise OSError("activation failed")
        move(source, destination)

    launches = [OSError("cannot launch"), MagicMock()] if stage == "launch" else None
    with (
        patch.object(helper_module, "wait_for_process_exit"),
        patch.object(helper_module, "move_path", side_effect=move_entry),
        patch.object(helper_module, "_launch", side_effect=launches) as launch,
        patch.object(helper_module, "_wait_until_ready", side_effect=TimeoutError("no marker")),
        pytest.raises(OSError, match=message),
    ):
        apply_update(plan)
    assert launch.call_count == (1 if stage in {"preflight", "activation"} else 2)
    launch.assert_called_with(plan.install_dir / plan.executable)
    assert (plan.install_dir / plan.executable).read_text() == "exe-old"
    assert (plan.install_dir / "_internal/runtime.txt").read_text() == "old"
    assert (plan.install_dir / "data/config.json").read_text() == "preserved"
    assert not plan.ready_file.parent.exists()


def test_helper_rejects_staging_from_a_different_transaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = make_plan(tmp_path)
    updates = plan.log_file.parent
    monkeypatch.setattr(sys, "executable", str(updates / "helper"))
    plan_file = plan.ready_file.parent / "update-plan.json"
    document = {"schema_version": 1, **asdict(plan), "staging_dir": updates / "other/staging/app"}
    plan_file.write_text(json.dumps(document, default=str), encoding="utf-8")
    with pytest.raises(ValueError, match="transaction layout"):
        helper_module.load_plan(plan_file)


def test_helper_refuses_to_restart_with_an_existing_backup(tmp_path: Path) -> None:
    plan = make_plan(tmp_path)
    plan.backup_dir.mkdir()
    saved = plan.backup_dir / plan.executable
    saved.write_bytes(b"previous backup")
    with (
        patch.object(helper_module, "wait_for_process_exit"),
        patch.object(helper_module, "_launch") as launch,
        pytest.raises(FileExistsError),
    ):
        apply_update(plan)
    launch.assert_not_called()
    assert saved.read_bytes() == b"previous backup"
    assert (plan.install_dir / plan.executable).read_text() == "exe-old"


@pytest.mark.parametrize("wait_error", [None, TimeoutError("parent")], ids=["exited", "unknown"])
def test_helper_preserves_partially_activated_transaction_on_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait_error: TimeoutError | None
) -> None:
    plan = make_plan(tmp_path)
    plan_file = plan.backup_dir.parent / "update-plan.json"
    document = json.dumps({"schema_version": 1, **asdict(plan)}, default=str)
    plan_file.write_text(document, encoding="utf-8")
    helper = str(plan.log_file.parent / "helper")
    monkeypatch.setattr(sys, "executable", helper)
    monkeypatch.setattr(sys, "argv", [helper, str(plan_file)])

    plan.backup_dir.mkdir()
    for entry in plan.old_managed_entries:
        (plan.install_dir / entry).rename(plan.backup_dir / entry)
    (plan.staging_dir / plan.executable).rename(plan.install_dir / plan.executable)
    with (
        patch.object(helper_module, "wait_for_process_exit", side_effect=wait_error),
        patch.object(helper_module, "_launch") as launch,
    ):
        assert helper_module.main() == 1
    launch.assert_not_called()
    assert plan_file.read_text(encoding="utf-8") == document
    assert (plan.install_dir / plan.executable).read_text() == "exe-new"
    assert (plan.staging_dir / "_internal/runtime.txt").read_text() == "new"
    assert (plan.backup_dir / plan.executable).read_text() == "exe-old"
    assert (plan.backup_dir / "_internal/runtime.txt").read_text() == "old"


def test_helper_restarts_intact_installation_when_backup_creation_fails(tmp_path: Path) -> None:
    plan = make_plan(tmp_path)
    with (
        patch.object(helper_module, "wait_for_process_exit"),
        patch.object(Path, "mkdir", side_effect=PermissionError("cannot create backup")),
        patch.object(helper_module, "_launch") as launch,
        pytest.raises(PermissionError, match="cannot create backup"),
    ):
        apply_update(plan)
    launch.assert_called_once_with(plan.install_dir / plan.executable)
    assert (plan.install_dir / plan.executable).read_text() == "exe-old"
    assert not plan.backup_dir.parent.exists()


def test_helper_preserves_transaction_when_backup_status_is_unknown(tmp_path: Path) -> None:
    plan = make_plan(tmp_path)
    with (
        patch.object(helper_module, "wait_for_process_exit"),
        patch.object(Path, "mkdir", side_effect=PermissionError("backup inaccessible")),
        patch.object(Path, "lstat", side_effect=PermissionError("backup inaccessible")),
        patch.object(helper_module, "_launch") as launch,
        pytest.raises(PermissionError, match="backup inaccessible"),
    ):
        apply_update(plan)
    launch.assert_not_called()
    assert (plan.staging_dir / plan.executable).read_text() == "exe-new"
    assert (plan.install_dir / plan.executable).read_text() == "exe-old"


def test_helper_keeps_backup_on_failed_restore(tmp_path: Path) -> None:
    plan = make_plan(tmp_path)
    move = helper_module.move_path

    def move_entry(source: Path, destination: Path) -> None:
        if source == plan.staging_dir / "_internal" or source == plan.backup_dir / plan.executable:
            raise OSError("locked")
        move(source, destination)

    with (
        patch.object(helper_module, "wait_for_process_exit"),
        patch.object(helper_module, "move_path", side_effect=move_entry),
        patch.object(helper_module, "_launch") as launch,
        pytest.raises(OSError, match="locked"),
    ):
        apply_update(plan)
    launch.assert_not_called()
    assert (plan.backup_dir / plan.executable).read_text() == "exe-old"
    assert (plan.backup_dir / "_internal/runtime.txt").read_text() == "old"


@pytest.mark.parametrize("error", [TimeoutError, PermissionError])
def test_helper_discards_only_staging_while_parent_may_still_run(tmp_path: Path, error: type[OSError]) -> None:
    plan = make_plan(tmp_path)
    transaction = plan.backup_dir.parent
    (transaction / "app.zip").write_bytes(b"archive")
    other = transaction.parent / "other"
    other.mkdir()
    with (
        patch.object(helper_module, "wait_for_process_exit", side_effect=error("parent")),
        patch.object(helper_module, "_launch") as launch,
        pytest.raises(error, match="parent"),
    ):
        apply_update(plan)
    launch.assert_not_called()
    assert (plan.install_dir / plan.executable).read_text() == "exe-old"
    assert not transaction.exists()
    assert other.is_dir()


def test_helper_never_rolls_back_under_a_live_updated_process(tmp_path: Path) -> None:
    plan = make_plan(tmp_path)
    process = MagicMock()
    process.poll.return_value = None
    process.terminate.side_effect = PermissionError("terminate denied")
    process.kill.side_effect = PermissionError("kill denied")
    with (
        patch.object(helper_module, "wait_for_process_exit"),
        patch.object(helper_module, "_launch", return_value=process) as launch,
        patch.object(helper_module, "_wait_until_ready", side_effect=TimeoutError("no marker")),
        pytest.raises(PermissionError, match="kill denied"),
    ):
        apply_update(plan)
    launch.assert_called_once()
    assert (plan.install_dir / plan.executable).read_text() == "exe-new"
    assert (plan.install_dir / "_internal/runtime.txt").read_text() == "new"
    assert (plan.backup_dir / plan.executable).read_text() == "exe-old"
    assert (plan.backup_dir / "_internal/runtime.txt").read_text() == "old"


def _release_json(version: str, *, host: str = "github.com", manifest_size: int = 100) -> bytes:
    return json.dumps(
        {
            "tag_name": f"v{version}",
            "html_url": f"https://github.com/releases/v{version}",
            "body": f"Notes for {version}",
            "draft": False,
            "prerelease": False,
            "assets": [
                {
                    "name": "update-manifest.json",
                    "browser_download_url": f"https://{host}/{version}.json",
                    "size": manifest_size,
                    "state": "uploaded",
                },
                {
                    "name": f"{version}.zip",
                    "browser_download_url": f"https://github.com/{version}.zip",
                    "size": 12,
                    "state": "uploaded",
                },
            ],
        }
    ).encode()


@pytest.mark.parametrize("flag", ["draft", "prerelease", None])
def test_publication_probe_checks_previous_tag(flag: str | None) -> None:
    workflow = release_published("v1.1.0")
    assert next(workflow) == ReleaseRequest("publication", f"{REPOSITORY_API_URL}/releases/tags/v1.1.0")
    data = json.loads(_release_json("1.1.0"))
    if flag:
        data[flag] = True
    with pytest.raises(StopIteration) as done:
        workflow.send(json.dumps(data).encode())
    assert done.value.value is (flag is None)


@pytest.mark.parametrize("version", ["1.1.0", "v1.1.0"])
def test_release_notes_accepts_version_or_tag(version: str) -> None:
    workflow = release_notes(version)
    assert next(workflow) == ReleaseRequest("installed_notes", f"{REPOSITORY_API_URL}/releases/tags/v1.1.0")
    with pytest.raises(StopIteration) as done:
        workflow.send(_release_json("1.1.0"))
    assert done.value.value == ("Notes for 1.1.0", "https://github.com/releases/v1.1.0")


@pytest.mark.parametrize("version", ["", " ", ".", ".."])
def test_release_notes_rejects_invalid_tag(version: str) -> None:
    with pytest.raises(UpdateError) as error:
        next(release_notes(version))
    assert error.value.code is UpdateErrorCode.INVALID_MANIFEST


@pytest.mark.parametrize("installed", ["1.0.0", "1.1.0"])
def test_check_release_selects_newer_platform_asset(installed: str) -> None:
    workflow = check_release(BuildInfo(installed, f"v{installed}", "a" * 40, 2))
    assert next(workflow) == ReleaseRequest("latest", f"{REPOSITORY_API_URL}/releases/latest")
    assert workflow.send(_release_json("1.1.0")) == ReleaseRequest("manifest", "https://github.com/1.1.0.json")
    manifest = _manifest("1.1.0", "1.0.0")
    with (
        patch("app.update.release.current_platform_key", return_value="linux-x86_64"),
        pytest.raises(StopIteration) as done,
    ):
        workflow.send(manifest.model_dump_json().encode())
    update = done.value.value
    if installed == "1.1.0":
        assert update is None
        return
    assert update.manifest == manifest
    assert update.asset.name == "1.1.0.zip"
    assert update.release_notes == "Notes for 1.1.0"


@pytest.mark.parametrize(
    ("release", "error"),
    [
        (_release_json("1.1.0", host="untrusted.test"), UpdateErrorCode.INVALID_URL),
        (_release_json("1.1.0", manifest_size=MAX_METADATA_BYTES + 1), UpdateErrorCode.INVALID_MANIFEST),
        (b'{"assets":"https://github.com/a?signature=private-value"}', UpdateErrorCode.INVALID_MANIFEST),
    ],
)
def test_check_release_rejects_unsafe_manifest_before_download(release: bytes, error: UpdateErrorCode) -> None:
    workflow = check_release(BuildInfo("1.0.0", "v1.0.0", None, 2))
    next(workflow)
    with pytest.raises(UpdateError) as caught:
        workflow.send(release)
    assert caught.value.code is error
    assert not caught.value.context
    assert "private-value" not in str(caught.value)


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


@pytest.fixture(params=[".zip", ".tar.gz"])
def full_package(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[UpdateInfo, bytes]:
    helper = tmp_path / "helper"
    helper.write_bytes(b"installed helper")
    monkeypatch.setattr(service, "IS_FROZEN", True)
    monkeypatch.setattr(service, "UPDATES_DIR", tmp_path / "updates")
    monkeypatch.setattr(service, "assets", MagicMock(update_helper=helper))
    manifest = _manifest("0.3.6", "0.2.0", protocol=1)
    executable = expected_executable_name()
    package = PackageManifest(
        schema_version=1,
        version=manifest.version,
        tag=manifest.tag,
        commit=manifest.commit,
        updater_protocol=manifest.updater_protocol,
        executable=executable,
        managed_entries=[executable, "package-manifest.json"],
    )
    files = {
        f"{service.APP_NAME}/{executable}": b"binary",
        f"{service.APP_NAME}/package-manifest.json": package.model_dump_json().encode(),
    }
    buffer = io.BytesIO()
    if request.param == ".zip":
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
    else:
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, data in files.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                entry.mode = 0o755
                archive.addfile(entry, io.BytesIO(data))
    content = buffer.getvalue()
    asset = manifest.assets["linux-x86_64"]
    asset.name = f"app{request.param}"
    asset.size = len(content)
    asset.sha256 = hashlib.sha256(content).hexdigest()
    return UpdateInfo(
        manifest, asset, "https://github.com/app", "https://github.com/release", "", manifest.version
    ), content


def test_prepare_full_preserves_handed_off_tree(full_package: tuple[UpdateInfo, bytes]) -> None:
    info, content = full_package
    events: list[tuple[DownloadPhase, int, int]] = []
    updater = UpdateService()
    prepared = updater.prepare(info, [memoryview(content)], lambda *event: events.append(event))
    assert events == [(DownloadPhase.FULL, 0, len(content)), (DownloadPhase.FULL, len(content), len(content))]
    assert all(phase is DownloadPhase.FULL for phase, _, _ in events)
    assert prepared.archive_path is not None
    executable = prepared.payload_dir / prepared.package_manifest.executable
    assert executable.read_bytes() == b"binary"
    plan = prepared.archive_path.parent / "update-plan.json"
    plan.touch()
    updater.discard(prepared)
    assert executable.is_file()
    plan.unlink()
    updater.discard(prepared)
    assert not prepared.archive_path.parent.exists()


@pytest.mark.parametrize("stage", ["download", "extract", "complete"])
def test_cancel_removes_staging(full_package: tuple[UpdateInfo, bytes], stage: str) -> None:
    info, content = full_package
    cancelled = threading.Event()

    def progress(_phase: DownloadPhase, done: int, _total: int) -> None:
        if stage == "download" and done:
            cancelled.set()

    def should_cancel() -> bool:
        if stage == "extract":
            return any(service.UPDATES_DIR.glob("*/staging/*/*"))
        return cancelled.is_set()

    def validate(info: UpdateInfo, payload: Path, package: PackageManifest) -> None:
        UpdateService._validate_package(info, payload, package)
        if stage == "complete":
            cancelled.set()

    updater = UpdateService()
    with (
        patch.object(updater, "_validate_package", validate),
        cancellation_scope(should_cancel),
        pytest.raises(UpdateCancelled),
    ):
        updater.prepare(info, [memoryview(content)], progress)
    assert not list(service.UPDATES_DIR.iterdir())


@pytest.mark.parametrize("case", ["short", "long", "corrupt", "package"])
def test_prepare_rejects_invalid_download(full_package: tuple[UpdateInfo, bytes], case: str) -> None:
    info, content = full_package
    expected = UpdateErrorCode.DOWNLOAD_SIZE_MISMATCH
    if case == "short":
        content = content[:-1]
    elif case == "long":
        content += b"!"
    elif case == "corrupt":
        content = b"!" + content[1:]
        expected = UpdateErrorCode.DOWNLOAD_CHECKSUM_MISMATCH
    else:
        info.manifest.commit = "b" * 40
        expected = UpdateErrorCode.PACKAGE_INVALID
    with pytest.raises(UpdateError) as error:
        UpdateService().prepare(info, [memoryview(content)], MagicMock())
    assert error.value.code is expected
    assert not list(service.UPDATES_DIR.iterdir())


def test_failed_archive_write_removes_staging(full_package: tuple[UpdateInfo, bytes]) -> None:
    info, content = full_package
    with patch.object(service.os, "fsync", side_effect=OSError("private-path")), pytest.raises(UpdateError) as error:
        UpdateService().prepare(info, [memoryview(content)], MagicMock())
    assert error.value.code is UpdateErrorCode.STAGING_FAILED
    assert "private-path" not in str(error.value)
    assert not list(service.UPDATES_DIR.iterdir())


def test_space_reserves_helper_before_download(full_package: tuple[UpdateInfo, bytes]) -> None:
    info, content = full_package
    available = len(content) * 5 + service.STAGING_METADATA_RESERVE
    with (
        patch.object(service.shutil, "disk_usage", return_value=MagicMock(free=available)),
        pytest.raises(UpdateError) as error,
    ):
        UpdateService().prepare(info, [], MagicMock())
    assert error.value.code is UpdateErrorCode.INSUFFICIENT_SPACE
    assert error.value.context == {"available": available, "required": available + len(b"installed helper")}
    assert not list(service.UPDATES_DIR.iterdir())


def test_update_chain_selects_highest_reachable_release() -> None:
    latest = _manifest("0.6.2", "0.5.0", ("0.5.3", "0.3.0"), ("0.3.8", "0.2.0"))
    for local, expected in [("0.2.7", "0.3.8"), ("0.3.0", "0.5.3"), ("0.5.0", "0.6.2")]:
        target = select_update_target(Version(local), latest)
        assert target is not None
        assert target.version == expected
    assert select_update_target(Version("0.6.2"), latest) is None
    assert select_update_target(Version("0.7.0"), latest) is None
    with pytest.raises(UpdateError) as error:
        select_update_target(Version("0.1.0"), latest)
    assert error.value.code is UpdateErrorCode.NO_UPGRADE_PATH


@pytest.mark.parametrize("case", ["valid", "untrusted", "size", "future", "malformed", "missing", "no-commit"])
def test_incremental_asset_is_optional_and_bound_to_selected_bridge(case: str) -> None:
    latest = _manifest("0.6.0", "0.5.0", ("0.5.3", "0.3.0"), protocol=3)
    bridge = _manifest("0.5.3", "0.3.0").model_dump()
    url = "https://github.com/0.5.3/update-data.bin"
    bridge["update_data"] = {
        "name": "update-data.bin",
        "format": 2 if case == "future" else 1,
        "size": 100,
        "sha256": "c" * 64,
        "index": {} if case == "malformed" else {"size": 50, "sha256": "d" * 64},
    }
    release = json.loads(_release_json("0.5.3"))
    if case != "missing":
        release["assets"].append(
            {
                "name": "update-data.bin",
                "size": 101 if case == "size" else 100,
                "state": "uploaded",
                "browser_download_url": "https://untrusted.test/data" if case == "untrusted" else url,
            }
        )
    local = BuildInfo("0.3.0", "v0.3.0", None if case == "no-commit" else "b" * 40, 2)
    workflow = check_release(local)
    next(workflow)
    workflow.send(_release_json("0.6.0"))
    workflow.send(latest.model_dump_json().encode())
    workflow.send(json.dumps(release).encode())
    with (
        patch("app.update.release.current_platform_key", return_value="linux-x86_64"),
        pytest.raises(StopIteration) as done,
    ):
        workflow.send(json.dumps(bridge).encode())
    assert done.value.value.update_data_url == (url if case == "valid" else None)
    assert done.value.value.asset_url == "https://github.com/0.5.3.zip"


@pytest.mark.parametrize("bridge", [("0.2.9", "0.2.0"), ("0.4.0", "0.2.0"), ("0.3.2", "0.3.0")])
def test_update_chain_rejects_gaps_cycles_and_non_extending_bridges(bridge: tuple[str, str]) -> None:
    with pytest.raises(ValueError, match="Invalid upgrade chain"):
        _manifest("0.4.0", "0.3.0", bridge)


@pytest.mark.parametrize("mismatch", [False, True])
def test_check_release_resolves_and_rechecks_bridge(mismatch: bool) -> None:
    latest = _manifest("0.6.0", "0.5.0", ("0.5.3", "0.3.0"), protocol=3)
    bridge = _manifest("0.5.3", "0.3.1" if mismatch else "0.3.0")
    workflow = check_release(BuildInfo("0.3.0", "v0.3.0", None, 2))
    assert next(workflow) == ReleaseRequest("latest", f"{REPOSITORY_API_URL}/releases/latest")
    assert workflow.send(_release_json("0.6.0")) == ReleaseRequest("manifest", "https://github.com/0.6.0.json")
    assert workflow.send(latest.model_dump_json().encode()) == ReleaseRequest(
        "target_release", f"{REPOSITORY_API_URL}/releases/tags/v0.5.3"
    )
    assert workflow.send(_release_json("0.5.3")) == ReleaseRequest("target_manifest", "https://github.com/0.5.3.json")
    if mismatch:
        with pytest.raises(UpdateError) as error:
            workflow.send(bridge.model_dump_json().encode())
        assert error.value.code is UpdateErrorCode.INVALID_MANIFEST
        return
    with (
        patch("app.update.release.current_platform_key", return_value="linux-x86_64"),
        pytest.raises(StopIteration) as done,
    ):
        workflow.send(bridge.model_dump_json().encode())
    info = done.value.value
    assert info.latest_version == "0.6.0"
    assert info.asset_url == "https://github.com/0.5.3.zip"
    assert info.release_notes == "Notes for 0.5.3"


def test_staging_log_keeps_system_codes_without_paths() -> None:
    failure = OSError(13, "private-message", "private-path", 32)
    error = UpdateErrorCode.STAGING_FAILED.error()
    error.__cause__ = failure
    logged = safe_update_exception(error)
    cause = str(logged.__cause__)
    assert f"errno={failure.errno}" in cause
    if sys.platform == "win32":
        assert "winerror=32" in cause
    assert "private" not in cause


def test_nested_cancellation_restores_outer_scope() -> None:
    outer = threading.Event()
    with cancellation_scope(outer.is_set):
        with pytest.raises(UpdateCancelled), cancellation_scope(lambda: True):
            checkpoint()
        checkpoint()
        outer.set()
        with cancellation_scope(lambda: False), pytest.raises(UpdateCancelled):
            checkpoint()
    checkpoint()


def test_cancellation_is_local_to_worker() -> None:
    active = threading.Event()
    done = threading.Event()

    def worker() -> None:
        with cancellation_scope(lambda: True):
            active.set()
            assert done.wait(5)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert active.wait(5)
        checkpoint()
    finally:
        done.set()
        thread.join()


def test_install_blocks_protocol_and_migration_before_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    local = BuildInfo("0.3.0", "v0.3.0", None, 2)
    latest = _manifest("0.4.0", "0.3.0")
    with pytest.raises(UpdateError) as error:
        validate_target(BuildInfo("0.3.0", "v0.3.0", None, 1), latest)
    assert error.value.code is UpdateErrorCode.PROTOCOL_UNSUPPORTED
    with pytest.raises(UpdateError) as error:
        validate_target(BuildInfo("0.2.7", "v0.2.7", None, 2), latest)
    assert error.value.code is UpdateErrorCode.NO_UPGRADE_PATH
    monkeypatch.setattr(service, "IS_FROZEN", True)
    monkeypatch.setattr(service, "get_build_info", lambda: local)
    monkeypatch.setattr(service, "migration_complete", lambda: False)
    monkeypatch.setattr(service, "assets", MagicMock(update_helper=Path("missing-helper")))
    updater = UpdateService()
    prepared = MagicMock()
    prepared.info.manifest = latest
    with pytest.raises(UpdateError) as error:
        updater.launch_helper(prepared)
    assert error.value.code is UpdateErrorCode.MIGRATION_PENDING
    prepared.info.manifest = _manifest("0.3.8", "0.2.0", protocol=1)
    with pytest.raises(UpdateError) as error:
        updater.launch_helper(prepared)
    assert error.value.code is UpdateErrorCode.HELPER_MISSING


def test_cancel_before_helper_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "IS_FROZEN", True)
    monkeypatch.setattr(service, "get_build_info", lambda: BuildInfo("0.3.0", "v0.3.0", None, 2))
    monkeypatch.setattr(service, "assets", MagicMock(update_helper=Path(__file__)))
    monkeypatch.setattr(service, "INSTALL_DIR", tmp_path)
    monkeypatch.setattr(service, "load_package_manifest", MagicMock())
    prepared = MagicMock()
    prepared.info.manifest = _manifest("0.3.8", "0.2.0", protocol=1)
    updater = UpdateService()
    with (
        patch.object(updater, "_start_helper") as launch,
        cancellation_scope(lambda: True),
        pytest.raises(UpdateCancelled),
    ):
        updater.launch_helper(prepared)
    launch.assert_not_called()


@pytest.mark.parametrize(
    "case", ["valid", "missing", "invalid", "size", "corrupt-copy", "plan-failure", "launch-failure"]
)
def test_launch_verifies_current_helper_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    plan = make_plan(tmp_path)
    assets = plan.install_dir / "_internal" / "app" / "assets"
    helper = assets / "updater" / "helper"
    metadata = assets / "build_info.json"
    updates = plan.log_file.parent
    plan_file = plan.ready_file.parent / "update-plan.json"
    local = BuildInfo("0.3.5", "v0.3.5", None, 2)
    prepared = MagicMock(payload_dir=plan.staging_dir)
    prepared.info.manifest = _manifest("0.3.6", "0.2.0", protocol=1)
    prepared.package_manifest.managed_entries = list(MANAGED_ENTRIES)
    prepared.package_manifest.executable = plan.executable
    monkeypatch.setattr(service, "IS_FROZEN", True)
    monkeypatch.setattr(service, "INSTALL_DIR", plan.install_dir)
    monkeypatch.setattr(service, "UPDATES_DIR", updates)
    monkeypatch.setattr(service, "get_build_info", lambda: local)
    monkeypatch.setattr(service, "assets", MagicMock(update_helper=helper, build_info=metadata))
    monkeypatch.setattr(service, "load_package_manifest", lambda _: prepared.package_manifest)
    if case == "missing":
        metadata.write_text("{}", encoding="utf-8")
    elif case == "invalid":
        metadata.write_text('{"update_helper":{"size":true,"sha256":"bad"}}', encoding="utf-8")
    elif case == "size":
        info = json.loads(metadata.read_bytes())
        info["update_helper"]["size"] += 1
        metadata.write_text(json.dumps(info), encoding="utf-8")
    elif case == "corrupt-copy":
        monkeypatch.setattr(service.shutil, "copyfile", lambda _src, dest: dest.write_bytes(b"bad"))
    elif case == "plan-failure":
        monkeypatch.setattr(service, "write_document", MagicMock(side_effect=OSError("disk full")))

    with patch("app.update.service.subprocess.Popen") as launch:
        if case == "valid":
            UpdateService().launch_helper(prepared)
            command = launch.call_args.args[0]
            copied = Path(command[0])
            assert copied.parent == updates
            assert copied.read_bytes() == b"old"
            assert Path(command[1]) == plan_file
            monkeypatch.setattr(sys, "executable", str(copied))
            loaded = helper_module.load_plan(plan_file)
            assert loaded.staging_dir == prepared.payload_dir.resolve()
            assert loaded.backup_dir == plan.backup_dir.resolve()
            if sys.platform != "win32":
                assert copied.stat().st_mode & 0o100
            return
        if case == "launch-failure":
            launch.side_effect = OSError("access denied")
        with pytest.raises(UpdateError) as error:
            UpdateService().launch_helper(prepared)
        expected = UpdateErrorCode.HELPER_FAILED if case.endswith("-failure") else UpdateErrorCode.HELPER_INVALID
        assert error.value.code is expected
        assert launch.called == (case == "launch-failure")
    assert not list(updates.glob("helper-*"))
    assert not plan_file.exists()
    assert helper.read_bytes() == b"old"


def test_cleanup_preserves_unowned_and_incomplete_updates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "UPDATES_DIR", tmp_path)
    backup = tmp_path / "transaction" / "backup" / "old"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b"recoverable")
    unrelated = tmp_path / "helper-user-files"
    unrelated.mkdir()
    helper = tmp_path / "helper-previous.exe"
    helper.touch()
    UpdateService.cleanup_old_helpers()
    assert backup.read_bytes() == b"recoverable"
    assert unrelated.is_dir()
    assert not helper.exists()


def test_helper_rejects_case_variant_of_unmanaged_file(tmp_path: Path) -> None:
    plan = make_plan(tmp_path)
    plan = replace(plan, old_managed_entries=(*MANAGED_ENTRIES, "lib"), new_managed_entries=(*MANAGED_ENTRIES, "Lib"))
    (plan.install_dir / "Lib").write_bytes(b"user")
    (plan.staging_dir / "Lib").write_bytes(b"package")
    with (
        patch("app.update_helper.wait_for_process_exit"),
        patch("app.update_helper._launch") as launch,
        pytest.raises(FileExistsError, match="Unmanaged"),
    ):
        apply_update(plan)
    launch.assert_called_once_with(plan.install_dir / plan.executable)
    assert (plan.install_dir / "Lib").read_bytes() == b"user"
    assert not plan.backup_dir.exists()


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/x",
        "https://untrusted.test/x",
        "https://user@github.com/x",
        "https://github.com/x\r\n",
        "https://[invalid/x",
    ],
)
def test_release_download_rejects_untrusted_urls(url: str) -> None:
    with pytest.raises(UpdateError) as error:
        validate_url(url)
    assert error.value.code is UpdateErrorCode.INVALID_URL
    assert url not in str(error.value)
