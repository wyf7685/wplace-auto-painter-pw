import os
from pathlib import Path

import pytest

from app import assets


@pytest.fixture
def scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(assets, "ROOT", tmp_path)
    monkeypatch.setattr(assets, "_scripts", {})
    directory = tmp_path / assets.SCRIPTS
    directory.mkdir()
    return directory


def test_rebuilt_script_is_used_without_restarting(scripts: Path) -> None:
    path = scripts / "paint_init.js"
    path.write_text("first({{patch_version}})", encoding="utf-8")
    assert assets.paint_init("12") == "first(12)"
    assert assets.paint_init("13") == "first(13)"

    updated = path.stat().st_mtime_ns + 2_000_000_000
    path.write_text("other({{patch_version}})", encoding="utf-8")
    os.utime(path, ns=(updated, updated))
    assert assets.paint_init("14") == "other(14)"


def test_script_recovers_after_missing_build_output(scripts: Path) -> None:
    path = scripts / "page_init.js"
    with pytest.raises(FileNotFoundError, match="build-browser-scripts"):
        assets.page_init()
    path.write_text("init()", encoding="utf-8")
    assert assets.page_init() == "init()"

    mtime = path.stat().st_mtime_ns
    path.unlink()
    with pytest.raises(FileNotFoundError, match=r"page_init\.js"):
        assets.page_init()
    path.write_text("next()", encoding="utf-8")
    os.utime(path, ns=(mtime, mtime))
    assert assets.page_init() == "next()"


def test_invalid_script_reports_decoding_error_and_can_be_repaired(scripts: Path) -> None:
    path = scripts / "page_init.js"
    path.write_bytes(b"\xff")
    with pytest.raises(UnicodeDecodeError):
        assets.page_init()
    path.write_text("repaired()", encoding="utf-8")
    assert assets.page_init() == "repaired()"
