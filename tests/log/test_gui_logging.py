import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import loguru
import pytest
from PySide6.QtWidgets import QApplication
from qfluentwidgets import Theme, qconfig, setTheme

import app.gui.logging.log_viewer as log_viewer_module
import app.gui.state as state_module
from app.gui.logging import AnsiLogViewer, LogEntry
from app.gui.logging.ansi import LOG_BG
from app.log import logger


@pytest.fixture
def qt_app() -> Iterator[QApplication]:
    app_instance = QApplication.instance()
    app = app_instance if isinstance(app_instance, QApplication) else QApplication([])
    yield app
    app.processEvents()


@pytest.fixture
def log_viewer(qt_app: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[AnsiLogViewer]:
    monkeypatch.setattr(log_viewer_module, "_MAX_BLOCK_COUNT", 8)
    viewer = AnsiLogViewer(latest_sequence=lambda: 0)
    try:
        yield viewer
    finally:
        viewer.close()
        viewer.deleteLater()
        qt_app.processEvents()


@pytest.fixture
def captured_logs() -> Iterator[list[loguru.Message]]:
    messages: list[loguru.Message] = []
    sink_id = logger.add(messages.append, diagnose=False, backtrace=False)
    try:
        yield messages
    finally:
        logger.remove(sink_id)


@pytest.mark.parametrize("section", ["global", "users"])
def test_runtime_reports_config_section(
    section: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_logs: list[loguru.Message]
) -> None:
    import threading

    import app.config.model as config
    from app.exception import ConfigError, ConfigParseFailed
    from app.gui.runtime import TaskRuntime

    monkeypatch.setattr(config, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
    monkeypatch.setattr(config, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(config.GlobalConfig, "_cache", None)
    monkeypatch.setattr(config.UsersConfig, "_cache", None)
    (tmp_path / f"{section}.json").write_text("{", encoding="utf-8")
    runtime = TaskRuntime()
    errors: list[ConfigError] = []
    runtime.config_error_occurred.connect(errors.append)
    runtime._thread_main(threading.Event(), runtime.request, 0)

    (error,) = errors
    assert isinstance(error, ConfigParseFailed)
    assert error.section == section
    assert isinstance(error.__cause__, ValueError)
    assert any(f"section={section}" in message.record["message"] for message in captured_logs)


def test_corrupt_gui_state_logs_failure_and_restores_defaults(
    tmp_path: Path,
    captured_logs: list[loguru.Message],
) -> None:
    state_file = tmp_path / "gui_state.json"
    state_file.write_text("{", encoding="utf-8")
    state = state_module.GUIStateStore(state_file).load()

    assert state.main_window.top_left is None
    assert state.main_window.size is None
    assert len(captured_logs) == 1
    message = captured_logs[0]
    assert str(state_file) in message.record["message"]
    assert message.record["level"].name == "ERROR"
    exception = message.record["exception"]
    assert exception is not None
    assert exception.traceback is not None
    assert "ValidationError" in str(message)


def test_default_file_sink_keeps_gui_traceback_without_credentials(tmp_path: Path) -> None:
    script = """
import sys
from pathlib import Path
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
import app.const as constants
root = Path(sys.argv[1])
constants.LOGS_DIR = root / "logs"
constants.GLOBAL_CONFIG_FILE = root / "global.json"
constants.USERS_CONFIG_FILE = root / "users.json"
constants.TEMPLATES_DIR = root / "templates"
import app.gui.controller as controller_module
import app.gui.config.editor as editor_module
from app.log import logger, setup_logging
setup_logging(constants.LOGS_DIR)
app = QApplication([])
source = root / "source.png"
image = QImage(2, 2, QImage.Format.Format_ARGB32)
image.fill(0)
assert image.save(str(source))
editor = editor_module.ConfigEditorWidget()
editor.finish_pending_operations()
editor.add_user_btn.click()
card = editor.user_detail_card
card.set_value(("credentials", "token"), "private-test-token")
card.set_value(("credentials", "cf_clearance"), "private-test-cookie")
card.set_value(("_template_source",), str(source))
card.set_value(("template", "coords"), "0,0,0,0")
editor.global_form.set_value(("proxy",), "http://private-test-user:private-test-password@localhost:8080")
editor.global_form.set_value(("browser",), "invalid-browser")
results = []
editor.request_save(results.append, show_message=False)
editor.finish_pending_operations()
result = results[0]
assert not result.success
assert not constants.GLOBAL_CONFIG_FILE.exists()
assert not constants.USERS_CONFIG_FILE.exists()
from app.config import GlobalConfig
GlobalConfig._cache = None
constants.GLOBAL_CONFIG_FILE.write_text('{"browser": "private-load-token"}')
assert not controller_module.Controller._auto_update_check_enabled()
assert controller_module.Controller._desktop_notifications_enabled()
logger.complete()
editor.close()
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=Path(__file__).resolve().parents[2],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    log_files = list((tmp_path / "logs").glob("*.log"))
    assert len(log_files) == 1
    output = log_files[0].read_text(encoding="utf-8")
    assert "Traceback (most recent call last)" in output
    assert "ValidationError" in output
    assert str(tmp_path / "global.json") in output
    for secret in (
        "private-test-token",
        "private-test-cookie",
        "private-test-user",
        "private-test-password",
        "private-load-token",
    ):
        assert secret not in output
        assert secret not in result.stdout


def test_log_filter_uses_numeric_levels_and_restores_colored_records(log_viewer: AnsiLogViewer) -> None:
    log_viewer.append_entry(LogEntry(text="info contains [ERROR]", level_no=20, sequence=1))
    log_viewer.append_entry(LogEntry(text="success", level_no=25, sequence=2))
    log_viewer.append_entry(LogEntry(text="warning", level_no=30, sequence=3))
    log_viewer.append_entry(LogEntry(text="\x1b[31mfailure\ntraceback-detail\x1b[0m", level_no=40, sequence=4))
    log_viewer.append_entry(LogEntry(text="critical", level_no=50, sequence=5))
    document = log_viewer._text.document()
    error_color = document.find("failure").charFormat().foreground().color()
    assert error_color != document.find("info").charFormat().foreground().color()

    log_viewer._level_filter.setCurrentText("WARNING")
    assert log_viewer._text.toPlainText() == "warning\nfailure\ntraceback-detail\ncritical"
    log_viewer.append_entry(LogEntry(text="hidden debug", level_no=10, sequence=6))
    log_viewer._level_filter.setCurrentText("INFO")
    assert log_viewer._text.toPlainText() == (
        "info contains [ERROR]\nsuccess\nwarning\nfailure\ntraceback-detail\ncritical"
    )
    assert document.find("failure").charFormat().foreground().color() == error_color
    log_viewer._level_filter.setCurrentIndex(0)
    assert log_viewer._text.toPlainText().endswith("critical\nhidden debug")


def test_clear_discards_hidden_history_and_resets_the_first_visible_record(log_viewer: AnsiLogViewer) -> None:
    log_viewer._level_filter.setCurrentText("ERROR")
    log_viewer.append_entry(LogEntry(text="hidden", level_no=10, sequence=1))
    log_viewer.append_entry(LogEntry(text="visible", level_no=40, sequence=2))
    assert log_viewer._text.toPlainText() == "visible"
    log_viewer.clear()
    log_viewer._level_filter.setCurrentIndex(0)
    assert log_viewer._text.toPlainText() == ""
    log_viewer.append_entry(LogEntry(text="new record", level_no=20, sequence=3))
    assert log_viewer._text.toPlainText() == "new record"


def test_history_budget_evicts_whole_records_even_when_new_records_are_hidden(log_viewer: AnsiLogViewer) -> None:
    log_viewer._level_filter.setCurrentText("WARNING")
    log_viewer.append_entry(
        LogEntry(text="first\r\nsecond\rthird\u2029fourth\nfifth\u2028sixth", level_no=40, sequence=1)
    )
    log_viewer.append_entry(LogEntry(text="warning", level_no=30, sequence=3))
    log_viewer.append_entry(LogEntry(text="debug-1\ndebug-2", level_no=10, sequence=4))
    assert log_viewer._text.toPlainText() == "first\nsecond\nthird\nfourth\nfifth\nsixth\nwarning"

    log_viewer.append_entry(LogEntry(text="new debug", level_no=10, sequence=5))
    assert log_viewer._text.toPlainText() == "warning"
    log_viewer._level_filter.setCurrentIndex(0)
    assert log_viewer._text.toPlainText() == "warning\ndebug-1\ndebug-2\nnew debug"

    log_viewer._level_filter.setCurrentText("WARNING")
    log_viewer.append_entry(LogEntry(text="a\nb\nc\nd\ne", level_no=10, sequence=6))
    assert log_viewer._text.toPlainText() == ""
    log_viewer._level_filter.setCurrentIndex(0)
    assert log_viewer._text.toPlainText() == "debug-1\ndebug-2\nnew debug\na\nb\nc\nd\ne"


def test_oversized_record_keeps_document_limit_and_expires_as_a_whole(log_viewer: AnsiLogViewer) -> None:
    log_viewer.append_entry(LogEntry(text="\n".join(f"line-{index}" for index in range(9)), level_no=40, sequence=1))
    expected = "\n".join(f"line-{index}" for index in range(1, 9))
    assert log_viewer._text.toPlainText() == expected
    log_viewer._level_filter.setCurrentText("ERROR")
    assert log_viewer._text.toPlainText() == expected
    log_viewer.append_entry(LogEntry(text="next record", level_no=5, sequence=2))
    assert log_viewer._text.toPlainText() == ""
    log_viewer._level_filter.setCurrentIndex(0)
    assert log_viewer._text.toPlainText() == "next record"


def test_gui_captures_trace_independently_of_console_level(tmp_path: Path) -> None:
    script = """
import sys
from pathlib import Path
from PySide6.QtWidgets import QApplication
import app.const as constants
constants.LOGS_DIR = Path(sys.argv[1]) / "logs"
constants.CONFIG_FILE = Path(sys.argv[1]) / "config.json"
import app.log.setup as log_module
from app.log import logger
from app.gui.logging import AnsiLogViewer, LogBridge
log_module.get_log_level = lambda: 50
log_module.setup_logging(constants.LOGS_DIR)
app = QApplication([])
bridge = LogBridge()
viewer = AnsiLogViewer(latest_sequence=bridge.latest_sequence)
bridge.connect_receiver(viewer.append_entry)
bridge.start()
try:
    logger.trace("trace-event")
    logger.debug("debug-event")
    logger.complete()
    app.processEvents()
    assert "trace-event" in viewer._text.toPlainText()
    assert "debug-event" in viewer._text.toPlainText()
    viewer._level_filter.setCurrentText("ERROR")
    assert viewer._text.toPlainText() == ""
    viewer._level_filter.setCurrentText("TRACE")
    assert "trace-event" in viewer._text.toPlainText()
    assert "debug-event" in viewer._text.toPlainText()
finally:
    bridge.stop()
    viewer.close()
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=Path(__file__).resolve().parents[2],
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_log_handoff_reconciles_records_on_both_sides_of_snapshot(tmp_path: Path) -> None:
    script = """
import sys
from pathlib import Path
from PySide6.QtWidgets import QApplication
import app.const as constants
constants.LOGS_DIR = Path(sys.argv[1]) / "logs"
constants.CONFIG_FILE = Path(sys.argv[1]) / "config.json"
import app.log.setup as log_module
from app.log import logger
from app.gui.logging import AnsiLogViewer, LogBridge
log_module.get_log_level = lambda: 50
log_module.setup_logging(constants.LOGS_DIR)
app = QApplication([])
bridge = LogBridge()
viewer = AnsiLogViewer(latest_sequence=bridge.latest_sequence)
bridge.start()
original_buffer = LogBridge.buffer
def snapshot_with_arrivals(instance):
    logger.trace("before-snapshot")
    logger.complete()
    snapshot = original_buffer.fget(instance)
    logger.info("after-snapshot")
    logger.complete()
    return snapshot
try:
    logger.debug("before-subscription")
    logger.complete()
    LogBridge.buffer = property(snapshot_with_arrivals)
    bridge.connect_receiver(viewer.append_entry)
    app.processEvents()
    text = viewer._text.toPlainText()
    markers = ("before-subscription", "before-snapshot", "after-snapshot")
    assert all(text.count(marker) == 1 for marker in markers)
    assert text.index(markers[0]) < text.index(markers[1]) < text.index(markers[2])
finally:
    LogBridge.buffer = original_buffer
    bridge.stop()
    viewer.close()
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=Path(__file__).resolve().parents[2],
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_clear_rejects_pending_events_and_keeps_new_logs_after_sink_restart(tmp_path: Path) -> None:
    script = """
import sys
from pathlib import Path
from PySide6.QtWidgets import QApplication
import app.const as constants
constants.LOGS_DIR = Path(sys.argv[1]) / "logs"
constants.CONFIG_FILE = Path(sys.argv[1]) / "config.json"
import app.log.setup as log_module
from app.log import logger
from app.gui.logging import AnsiLogViewer, LogBridge
log_module.get_log_level = lambda: 50
log_module.setup_logging(constants.LOGS_DIR)
app = QApplication([])
bridge = LogBridge()
viewer = AnsiLogViewer(latest_sequence=bridge.latest_sequence)
bridge.connect_receiver(viewer.append_entry)
bridge.start()
try:
    logger.warning("queued-before-first-clear")
    logger.complete()
    assert viewer._text.toPlainText() == ""
    viewer.clear()
    viewer._level_filter.setCurrentText("ERROR")
    logger.error("queued-before-second-clear")
    logger.complete()
    viewer.clear()
    logger.debug("new-hidden-record")
    logger.error("new-visible-record")
    logger.complete()
    app.processEvents()
    text = viewer._text.toPlainText()
    assert "new-visible-record" in text
    assert "new-hidden-record" not in text
    assert "queued-before" not in text
    viewer._level_filter.setCurrentIndex(0)
    text = viewer._text.toPlainText()
    assert text.count("new-hidden-record") == 1
    assert text.count("new-visible-record") == 1
    assert text.index("new-hidden-record") < text.index("new-visible-record")
    assert "queued-before" not in text
    bridge.stop()
    bridge.start()
    logger.trace("after-restart")
    logger.complete()
    app.processEvents()
    assert viewer._text.toPlainText().count("after-restart") == 1
finally:
    bridge.stop()
    viewer.close()
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=Path(__file__).resolve().parents[2],
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("params", ["38;5;999", "48;2;999;0;0", "38;5;" + "1" * 5000])
def test_invalid_sgr_does_not_break_log_replay(log_viewer: AnsiLogViewer, params: str) -> None:
    text = f"\x1b[31mred\x1b[{params}mstill red\x1b[0m"
    log_viewer.append_entry(LogEntry(text=text, level_no=20, sequence=1))
    log_viewer._level_filter.setCurrentText("WARNING")
    log_viewer._level_filter.setCurrentText("INFO")
    document = log_viewer._text.document()
    assert document.toPlainText() == "redstill red"
    assert document.find("still").charFormat().foreground() == document.find("red").charFormat().foreground()


def test_non_sgr_escape_is_not_parsed_as_color(log_viewer: AnsiLogViewer) -> None:
    log_viewer.append_entry(LogEntry(text="\x1b[2Kstatus", level_no=20, sequence=1))
    assert log_viewer._text.toPlainText().endswith("status")


def test_log_viewer_keeps_terminal_style_across_theme_switches(log_viewer: AnsiLogViewer, qt_app: QApplication) -> None:
    previous_theme = qconfig.themeMode.value
    try:
        setTheme(Theme.DARK)
        qt_app.processEvents()
        dark_qss = log_viewer._text.styleSheet().lower()
        assert LOG_BG.name().lower() in dark_qss
        assert "rgba(255, 255, 255, 0.10)" in dark_qss

        setTheme(Theme.LIGHT)
        qt_app.processEvents()
        light_qss = log_viewer._text.styleSheet().lower()
        assert LOG_BG.name().lower() in light_qss
        assert "rgba(0, 0, 0, 0.15)" in light_qss
    finally:
        setTheme(previous_theme)
        qt_app.processEvents()
