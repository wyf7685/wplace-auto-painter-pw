import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

_BOOTSTRAP = """
import sys
import traceback
from pathlib import Path
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox, QSystemTrayIcon
import app.const as constants

root = Path(sys.argv[1])
constants.DATA_DIR = root / "data"
constants.LOGS_DIR = root / "logs"
constants.TEMPLATES_DIR = constants.DATA_DIR / "templates"
constants.UPDATES_DIR = constants.DATA_DIR / "updates"
constants.CONFIG_FILE = constants.DATA_DIR / "config.json"
constants.CONFIG_SCHEMA_FILE = constants.DATA_DIR / ".config.schema.json"
for path in (constants.DATA_DIR, constants.TEMPLATES_DIR, constants.UPDATES_DIR):
    path.mkdir(parents=True)

from app.config import Config
from app.gui.controller import Controller
from app.log import logger

messages = []
logger.add(lambda message: messages.append(message.record), diagnose=False, backtrace=False)
QSystemTrayIcon.isSystemTrayAvailable = staticmethod(lambda: False)
controller = Controller()
controller.updater._state = "idle"
checks = []
controller.updater.check = lambda *, notify_errors: checks.append(notify_errors)
controller.updater.cleanup_old_helpers = lambda: None
"""


def _run_scenario(tmp_path: Path, script: str) -> None:
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _BOOTSTRAP + dedent(script), str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=Path(__file__).resolve().parent.parent,
        env=os.environ | {"QT_QPA_PLATFORM": "offscreen"},
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_first_run_checks_updates_from_controller_run(tmp_path: Path) -> None:
    _run_scenario(
        tmp_path,
        """
        def check_updates(*, notify_errors):
            checks.append(notify_errors)
            controller.exit_app(source="startup_check")

        controller.updater.check = check_updates
        QTimer.singleShot(5000, lambda: controller.app.exit(3))
        try:
            controller.run()
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("Controller.run must exit")
        assert checks == [False]
        assert not constants.CONFIG_FILE.exists()
        assert not any(record["level"].no >= 40 for record in messages)
        logger.complete()
        """,
    )


def test_saved_preferences_control_pending_update_checks(tmp_path: Path) -> None:
    _run_scenario(
        tmp_path,
        """
        controller.window.show_main_window()
        controller.app.processEvents()
        assert controller.window.isVisible()
        assert not constants.CONFIG_FILE.exists()
        controller._initial_update_timer.setInterval(0)
        controller._sync_auto_update_checks()
        assert controller._update_timer.isActive()
        assert controller._initial_update_timer.isActive()
        assert not any(record["level"].no >= 40 for record in messages)

        editor = controller.window.config_editor
        card = editor.user_detail_card
        card.token_edit.setPlainText("test-token")
        card.file_id_edit.setText("template")
        (constants.TEMPLATES_DIR / "template.png").write_bytes(b"template")
        editor.check_update_cb.setChecked(False)
        save_button = controller.window._tool_rows[0].save_btn
        QTest.mouseClick(save_button, Qt.MouseButton.LeftButton)
        assert Config.load().check_update is False
        assert not controller._update_timer.isActive()
        assert not controller._initial_update_timer.isActive()
        controller.app.processEvents()
        assert checks == []

        editor.check_update_cb.setChecked(True)
        card.token_edit.clear()
        QTest.mouseClick(save_button, Qt.MouseButton.LeftButton)
        assert Config.load().check_update is False
        assert not controller._update_timer.isActive()
        assert editor.has_unsaved_changes()

        card.token_edit.setPlainText("test-token")
        QTest.mouseClick(save_button, Qt.MouseButton.LeftButton)
        assert Config.load().check_update is True
        controller.app.processEvents()
        assert checks == [False]
        assert controller._update_timer.isActive()
        assert not controller._initial_update_timer.isActive()

        QTest.mouseClick(save_button, Qt.MouseButton.LeftButton)
        controller.app.processEvents()
        assert checks == [False]

        editor.check_update_cb.setChecked(False)
        assert editor.save_to_disk(show_message=False).success
        controller._automatic_update_check()
        assert checks == [False]
        editor.check_update_cb.setChecked(True)
        assert editor.save_to_disk(show_message=False).success
        controller.app.processEvents()
        assert checks == [False, False]

        Config._cache = None
        constants.CONFIG_FILE.write_text("{", encoding="utf-8")
        controller._sync_auto_update_checks()
        assert not controller._update_timer.isActive()
        assert not controller._initial_update_timer.isActive()
        assert any(
            record["exception"] is not None
            and "Failed to read automatic update setting" in record["message"]
            for record in messages
        )
        controller.window.allow_exit()
        controller.window.close()
        controller.bridge.stop()
        controller._instance_lock.unlock()
        logger.complete()
        """,
    )


@pytest.mark.parametrize("source", ["window", "tray"])
def test_exit_actions_log_cancelled_failed_save_and_completed_exit(tmp_path: Path, source: str) -> None:
    _run_scenario(
        tmp_path,
        f"source = {source!r}\n"
        + dedent(
            """
            def trigger_exit():
                if source == "window":
                    QTest.mouseClick(controller.window._tool_rows[0].exit_btn, Qt.MouseButton.LeftButton)
                else:
                    controller.tray.contextMenu().actions()[-1].trigger()

            def scenario():
                try:
                    assert controller.window.isVisible()
                    editor = controller.window.config_editor
                    save_results = []
                    save_to_disk = editor.save_to_disk

                    def record_save(*, show_message):
                        result = save_to_disk(show_message=show_message)
                        save_results.append(result)
                        return result

                    editor.save_to_disk = record_save
                    editor.proxy_edit.setText("http://localhost:8080")
                    QMessageBox.question = staticmethod(lambda *args: QMessageBox.StandardButton.Cancel)
                    trigger_exit()
                    assert not controller.window._allow_close
                    assert editor.has_unsaved_changes()
                    assert save_results == []

                    QMessageBox.question = staticmethod(lambda *args: QMessageBox.StandardButton.Save)
                    trigger_exit()
                    assert len(save_results) == 1
                    assert not save_results[0].success
                    assert save_results[0].field == "token"
                    controller.app.processEvents()
                    assert controller.app.focusWidget() is editor.user_detail_card.token_edit
                    assert not controller.window._allow_close
                    assert not constants.CONFIG_FILE.exists()

                    QMessageBox.question = staticmethod(lambda *args: QMessageBox.StandardButton.Discard)
                    trigger_exit()
                    assert controller.window._allow_close
                    assert len(save_results) == 1
                except BaseException:
                    traceback.print_exc()
                    controller.app.exit(2)

            QTimer.singleShot(50, scenario)
            QTimer.singleShot(5000, lambda: controller.app.exit(3))
            try:
                controller.run()
            except SystemExit as exc:
                assert exc.code == 0
            else:
                raise AssertionError("Controller.run must exit")
            logger.complete()
            texts = [record["message"] for record in messages]
            action = "User clicked GUI exit button" if source == "window" else "User triggered tray exit action"
            assert texts.count(action) == 3
            assert sum(f"GUI exit requested; source={source}" in text for text in texts) == 3
            assert sum(f"GUI exit blocked by unsaved configuration; source={source}" in text for text in texts) == 2
            assert sum(f"GUI exit accepted; source={source}" in text for text in texts) == 1
            assert f"GUI exited; exit_code=0, source={source}" in texts
            """
        ),
    )
