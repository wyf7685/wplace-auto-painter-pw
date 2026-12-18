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
