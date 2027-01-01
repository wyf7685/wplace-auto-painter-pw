import hashlib
import io
import json
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from app.const import APP_NAME, UPDATER_NAME
from scripts.release import package
from scripts.release.declaration import read_project_version
from scripts.release.inventory import inventory_archive

from .helpers import platform_files


@pytest.mark.skipif(sys.platform == "win32", reason="Linux packaging requires POSIX executable bits")
def test_tar_writes_manifest_and_helper_first_without_changing_install_order(tmp_path: Path) -> None:
    bundle = tmp_path / APP_NAME
    helper = f"app/assets/updater/{UPDATER_NAME}"
    files = platform_files(
        "linux-x86_64", {helper: b"exe", f"other/{UPDATER_NAME}": b"other"}, version=read_project_version()
    )
    manifest = json.loads(files["package-manifest.json"])
    manifest["update_helper"] = {"size": 3, "sha256": hashlib.sha256(b"exe").hexdigest()}
    files["package-manifest.json"] = json.dumps(manifest).encode()
    for name, data in files.items():
        path = bundle / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (bundle / APP_NAME).chmod(0o755)
    (bundle / "_internal" / helper).chmod(0o755)

    path, _ = package.package_asset(bundle, "linux-x86_64", tmp_path)
    with tarfile.open(path, "r|gz") as archive:
        first = archive.next()
        assert first is not None
        assert first.name == f"{APP_NAME}/package-manifest.json"
        stream = archive.extractfile(first)
        assert stream is not None
        with stream:
            assert stream.read() == files["package-manifest.json"]
        second = archive.next()
        assert second is not None
        assert second.name == f"{APP_NAME}/_internal/{helper}"
        assert second.mode & 0o100

    # The release inventory rejects duplicates, including a second copy under _internal.
    inventory, _ = inventory_archive(path, destination=None)
    assert {entry.path for entry in inventory.files} == files.keys()


@pytest.mark.parametrize("suffix", [".zip", ".tar.gz"])
@pytest.mark.parametrize("case", ["valid", "corrupt", "wrong-size"])
def test_verify_archived_helper(tmp_path: Path, suffix: str, case: str) -> None:
    path = tmp_path / f"app{suffix}"
    digest = hashlib.sha256(b"exe").hexdigest()
    spec = {"size": 4 if case == "wrong-size" else 3, "sha256": digest}
    assets = f"{APP_NAME}/_internal/app/assets"
    helper = f"{assets}/updater/{UPDATER_NAME}"
    metadata = f"{APP_NAME}/package-manifest.json"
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
        assert package._verify_archived_helper(path).sha256 == digest
    else:
        with pytest.raises(ValueError, match="does not match"):
            package._verify_archived_helper(path)


def test_reject_non_executable_linux_helper(tmp_path: Path) -> None:
    path = tmp_path / "app.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        member = tarfile.TarInfo(f"{APP_NAME}/_internal/app/assets/updater/{UPDATER_NAME}")
        member.size = 3
        member.mode = 0o644
        archive.addfile(member, io.BytesIO(b"exe"))
    with pytest.raises(ValueError, match="not executable"):
        package._verify_archived_helper(path)
