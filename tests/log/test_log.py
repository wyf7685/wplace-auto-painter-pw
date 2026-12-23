import subprocess
import sys
from pathlib import Path

import anyio
import anyio.lowlevel
import loguru
import pytest

from app.log import escape_tag, log_format, log_prefix_width, logger, user_logger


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


def test_user_prefix_preserves_literal_identifier_and_message_colors() -> None:
    identifier = r"a\<red>{name}</red>"
    plain: list[loguru.Message] = []
    colored: list[loguru.Message] = []
    plain_id = logger.add(plain.append, format=log_format, colorize=False, diagnose=False)
    color_id = logger.add(colored.append, format=log_format, colorize=True, diagnose=False)
    try:
        user_logger(identifier).info("Selected <g>{}</>", "Green")
        logger.info("Ready")
    finally:
        logger.remove(color_id)
        logger.remove(plain_id)

    bound, global_message = plain
    assert bound.record["message"] == "Selected Green"
    assert bound.record["extra"]["user_id"] == identifier
    assert bound.endswith(f"[INFO] {__name__} | {identifier} | Selected Green\n")
    assert bound.index("Selected") == log_prefix_width(__name__, "INFO", identifier)
    assert global_message.endswith(f"[INFO] {__name__} | Ready\n")
    assert "user_id" not in global_message.record["extra"]
    assert f"\x1b[95m{identifier}\x1b[0m" in colored[0]
    assert "Selected \x1b[32mGreen\x1b[0m" in colored[0]


def test_bound_loggers_keep_user_identity_across_concurrent_tasks() -> None:
    messages: list[loguru.Message] = []

    async def emit(identifier: str) -> None:
        log = user_logger(identifier)
        await anyio.lowlevel.checkpoint()
        log.info("Event for {}", identifier)

    async def run() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(emit, "alice")
            group.start_soon(emit, "bob")

    sink = logger.add(messages.append, format=log_format, diagnose=False)
    try:
        anyio.run(run)
    finally:
        logger.remove(sink)
    assert sorted(message.split(" | ", 1)[1] for message in messages) == [
        "alice | Event for alice\n",
        "bob | Event for bob\n",
    ]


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
from app.log import escape_tag, setup_logging, user_logger
logger.info(escape_tag("before"))
assert messages == ["before\\n"]
assert not const.LOGS_DIR.exists()

sys.stdout = None
setup_logging(root / "custom")
try:
    raise ValueError("file-only")
except ValueError:
    user_logger("alice").exception("<r>Failed</>")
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
    output = log_file.read_text("utf-8")
    assert " | alice | Failed\nTraceback" in output
    assert "ValueError: file-only" in output
    assert "\x1b" not in output
