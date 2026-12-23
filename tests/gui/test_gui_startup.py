import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.const import APP_NAME

ROOT = Path(__file__).resolve().parents[2]
PROBE = Path(__file__).resolve().with_name("gui_startup_probe.py")


@pytest.mark.parametrize("ready_writable", [True, False])
def test_startup_ready_handshake_and_shutdown(tmp_path: Path, ready_writable: bool) -> None:
    update = tmp_path / "update"
    if not ready_writable:
        update.write_text("not a directory", encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - Fixed local probe and interpreter, no shell.
        [sys.executable, str(PROBE), str(tmp_path)],
        cwd=ROOT,
        env=os.environ | {"QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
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
