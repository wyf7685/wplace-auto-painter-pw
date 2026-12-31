import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QLockFile

from app.const import APP_NAME
from app.i18n import Lang

ROOT = Path(__file__).resolve().parents[2]
PROBE = Path(__file__).resolve().with_name("gui_startup_probe.py")


def _probe(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - Fixed local probe and interpreter, no shell.
        [sys.executable, str(PROBE), *args, str(tmp_path)],
        cwd=ROOT,
        env=os.environ | {"QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_frozen_second_instance_skips_runtime_initialization(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    settings = data / "global.json"
    settings.write_text('{"language":"en_US"}', encoding="utf-8")
    lock_path = data / f".{APP_NAME}.lock"
    owner = QLockFile(str(lock_path))
    assert owner.tryLock(0)
    try:
        result = _probe(tmp_path, "--frozen", "--no-gui")
        assert result.returncode == 0, result.stderr
        default = Lang()
        default.set_language(None)
        assert (tmp_path / "dialog").read_text("utf-8") == default.translate("controller.already_running")
        assert set(data.iterdir()) == {settings, lock_path}
        assert not (tmp_path / "logs").exists()
        assert not (tmp_path / "update").exists()
    finally:
        owner.unlock()


def test_startup_failure_releases_lock(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "templates").write_text("not a directory", encoding="utf-8")
    result = _probe(tmp_path)
    assert result.returncode == 1, result.stderr
    assert not (data / f".{APP_NAME}.lock").exists()
    assert not (tmp_path / "update").exists()
    assert not (data / "users.json").exists()


def test_invalid_data_directory_reports_lock_error(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.write_text("file", encoding="utf-8")
    result = _probe(tmp_path)
    assert result.returncode == 1, result.stderr
    assert str(data) in (tmp_path / "dialog").read_text("utf-8")
    assert data.read_text("utf-8") == "file"


def test_version_skips_runtime_and_qt(tmp_path: Path) -> None:
    result = _probe(tmp_path, "--version")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(f"{APP_NAME} ")
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "logs").exists()


@pytest.mark.parametrize("with_settings", [False, True])
def test_headless_initializes_split_config_without_qt(tmp_path: Path, with_settings: bool) -> None:
    data = tmp_path / "data"
    data.mkdir()
    settings = data / "global.json"
    legacy = data / "config.json"
    original = b"{" if with_settings else b'{"language":"lzh","users":[{}]}'
    legacy.write_bytes(original)
    if with_settings:
        settings.write_text('{"language":"en_US"}', encoding="utf-8")
    result = _probe(tmp_path, "--no-gui")
    assert result.returncode == 0, result.stderr
    if with_settings:
        assert (tmp_path / "check").read_text("utf-8") == "en_US"
    assert settings.exists() == with_settings
    assert not (data / "users.json").exists()
    assert legacy.read_bytes() == original
    for name in (".global.schema.json", ".users.schema.json"):
        assert (data / name).is_file()


@pytest.mark.parametrize("failure", ["flush", "replace"])
def test_failed_readiness_write_never_publishes_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from app.gui.application import Application

    application = Application.__new__(Application)
    qt_app = Mock()
    application.app = qt_app
    ready = tmp_path / "ready"
    application._ready_file = ready

    def fail(*_args: object) -> None:
        assert not ready.exists()
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync" if failure == "flush" else "replace", fail)
    application._mark_update_ready()
    qt_app.exit.assert_called_once_with(1)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("ready_writable", [True, False])
def test_startup_ready_handshake_and_shutdown(tmp_path: Path, ready_writable: bool) -> None:
    update = tmp_path / "update"
    if not ready_writable:
        update.write_text("not a directory", encoding="utf-8")
    result = _probe(tmp_path)
    output = result.stdout + result.stderr
    assert result.returncode == (0 if ready_writable else 1), output
    logs = "".join(path.read_text("utf-8") for path in (tmp_path / "logs").glob("*.log"))
    assert "GUI exited;" in logs, output
    if not ready_writable:
        assert "source=update_readiness_failure" in output, output
    data = tmp_path / "data"
    assert not (data / f".{APP_NAME}.lock").exists(), output
    assert not (data / "config.json").exists(), output
    assert (data / "gui_state.json").is_file(), output
    check = tmp_path / "check"
    if ready_writable:
        ready = update / "ready"
        assert ready.is_file(), output
        assert ready.read_text(encoding="utf-8") == "ready\n", output
        assert check.is_file(), output
        assert check.read_text(encoding="utf-8") == "False", output
    else:
        assert not check.exists(), output
