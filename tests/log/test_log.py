import subprocess
import sys
from pathlib import Path

import pytest

from app.log import escape_tag, logger


@pytest.mark.parametrize("count", range(5))
def test_escape_tag_preserves_backslashes_for_colorized_logs(count: int) -> None:
    text = "path" + "\\" * count + "<boom>"
    captured: list[str] = []
    sink_id = logger.add(lambda msg: captured.append(str(msg)), colorize=True, format="{message}")
    try:
        logger.opt(colors=True).info(f"Safe: {escape_tag(text)}")
    finally:
        logger.remove(sink_id)
    assert captured == [f"Safe: {text}\n"]


def test_import_preserves_existing_sink_and_setup_works_without_stdout(tmp_path: Path) -> None:
    script = """
import sys
from pathlib import Path
from loguru import logger
from app import const

root = Path(sys.argv[1])
const.LOGS_DIR = root / "default"
logger.remove()
messages = []
logger.add(messages.append, format="{message}", diagnose=False)
from app.log import escape_tag, setup_logging
logger.info(escape_tag("before"))
assert messages == ["before\\n"]
assert not const.LOGS_DIR.exists()

sys.stdout = None
setup_logging(root / "custom")
logger.debug("file-only")
logger.complete()
assert messages == ["before\\n"]
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "default").exists()
    [log_file] = (tmp_path / "custom").glob("*.log")
    assert "file-only" in log_file.read_text("utf-8")
