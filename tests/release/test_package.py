import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

from app.const import APP_NAME, UPDATER_NAME
from scripts.release import package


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
