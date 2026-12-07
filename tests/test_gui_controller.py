import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

_BOOTSTRAP = r"""
import struct
import sys
import traceback
import zlib
from pathlib import Path
from PySide6.QtCore import QEventLoop, Qt, QTimer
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

def tiny_png():
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data) & 0xFFFFFFFF)
    header = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    pixels = zlib.compress(b"\x00\xff\x00\x00\xff")
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")

def configure_user(editor, token="test-token"):
    key = editor.session.selected_key
    assert key is not None
    editor.select_user(key)
    editor.user_detail_card.set_value(("credentials", "token"), token)
    editor.user_detail_card.set_value(("template", "file_id"), "template")
    editor.user_detail_card.set_value(("template", "coords"), "0,0,0,0")
    (constants.TEMPLATES_DIR / "template.png").write_bytes(tiny_png())

def hold_next_save():
    import threading
    import app.gui.config.editor as editor_module

    started = threading.Event()
    release = threading.Event()
    save_session = editor_module.save_session

    def held_save(session, *, config_file, templates_dir):
        started.set()
        if not release.wait(10):
            raise TimeoutError("test did not release held save")
        return save_session(session, config_file=config_file, templates_dir=templates_dir)

    editor_module.save_session = held_save
    return started, release

def wait_until(predicate, timeout=5000):
    if predicate():
        return
    loop = QEventLoop()
    poll = QTimer(loop)
    deadline = QTimer(loop)
    deadline.setSingleShot(True)
    poll.timeout.connect(lambda: loop.quit() if predicate() else None)
    deadline.timeout.connect(loop.quit)
    poll.start(10)
    deadline.start(timeout)
    loop.exec()
    poll.stop()
    deadline.stop()
    assert predicate(), "timed out waiting for asynchronous GUI result"
"""


def _run_scenario(tmp_path: Path, script: str) -> None:
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _BOOTSTRAP + dedent(script), str(tmp_path)],
        capture_output=True,
        cwd=Path(__file__).resolve().parent.parent,
        env=os.environ | {"QT_QPA_PLATFORM": "offscreen"},
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, (result.stdout + result.stderr).decode("utf-8", errors="backslashreplace")


def test_first_run_checks_updates_from_controller_run(tmp_path: Path) -> None:
    _run_scenario(
        tmp_path,
        """
        def check_updates(*, notify_errors):
            checks.append(notify_errors)
            controller.exit_app(source="startup_check")

        controller.updater.check = check_updates
        controller._initial_update_timer.setInterval(0)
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
        editor = controller.window.config_editor
        configure_user(editor)
        save_results = []
        editor.save_finished.connect(save_results.append)
        save_button = controller.window._tool_rows[0].save_btn

        controller._initial_update_timer.setInterval(60000)
        controller._sync_auto_update_checks()
        assert controller._update_timer.isActive()
        assert controller._initial_update_timer.isActive()
        assert not any(record["level"].no >= 40 for record in messages)

        editor.select_globals()
        editor.global_form.set_value(("check_update",), False)
        QTest.mouseClick(save_button, Qt.MouseButton.LeftButton)
        wait_until(lambda: len(save_results) == 1)
        assert save_results[-1].success
        assert Config.load().check_update is False
        assert not controller._update_timer.isActive()
        assert not controller._initial_update_timer.isActive()
        assert checks == []

        editor.global_form.set_value(("check_update",), True)
        editor.select_user(editor.session.users[0].key)
        editor.user_detail_card.set_value(("credentials", "token"), "")
        QTest.mouseClick(save_button, Qt.MouseButton.LeftButton)
        wait_until(lambda: len(save_results) == 2)
        assert not save_results[-1].success
        assert Config.load().check_update is False
        assert not controller._update_timer.isActive()
        assert editor.has_unsaved_changes()

        editor.user_detail_card.set_value(("credentials", "token"), "test-token")
        controller._initial_update_timer.setInterval(0)
        QTest.mouseClick(save_button, Qt.MouseButton.LeftButton)
        wait_until(lambda: len(save_results) == 3)
        wait_until(lambda: checks == [False])
        assert save_results[-1].success
        assert Config.load().check_update is True
        assert controller._update_timer.isActive()
        assert not controller._initial_update_timer.isActive()

        QTest.mouseClick(save_button, Qt.MouseButton.LeftButton)
        wait_until(lambda: len(save_results) == 4)
        assert save_results[-1].success
        assert checks == [False]

        editor.select_globals()
        editor.global_form.set_value(("check_update",), False)
        saved = []
        editor.request_save(saved.append, show_message=False)
        wait_until(lambda: bool(saved))
        assert saved[-1].success
        controller._automatic_update_check()
        assert checks == [False]

        editor.global_form.set_value(("check_update",), True)
        saved.clear()
        editor.request_save(saved.append, show_message=False)
        wait_until(lambda: bool(saved))
        assert saved[-1].success
        wait_until(lambda: checks == [False, False])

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


@pytest.mark.parametrize(
    ("language", "button_labels"),
    [
        ("zh_CN", ("\u4fdd\u5b58", "\u4e0d\u4fdd\u5b58", "\u53d6\u6d88")),
        ("en_US", ("Save", "Discard", "Cancel")),
    ],
)
@pytest.mark.parametrize("source", ["window", "tray"])
def test_exit_actions_log_cancelled_failed_save_and_completed_exit(
    tmp_path: Path, source: str, language: str, button_labels: tuple[str, str, str]
) -> None:
    _run_scenario(
        tmp_path,
        f"source = {source!r}\nlanguage = {language!r}\nbutton_labels = {button_labels!r}\n"
        + dedent(
            """
            from app.i18n import lang

            lang.set_language(language)

            def trigger_exit(choice):
                if source == "window":
                    QTest.mouseClick(controller.window._tool_rows[0].exit_btn, Qt.MouseButton.LeftButton)
                else:
                    controller.tray.contextMenu().actions()[-1].trigger()
                wait_until(lambda: isinstance(controller.app.activeModalWidget(), QMessageBox))
                dialog = controller.app.activeModalWidget()
                buttons = (
                    QMessageBox.StandardButton.Save,
                    QMessageBox.StandardButton.Discard,
                    QMessageBox.StandardButton.Cancel,
                )
                assert tuple(dialog.button(button).text() for button in buttons) == button_labels
                assert dialog.defaultButton() is dialog.button(QMessageBox.StandardButton.Save)
                assert dialog.escapeButton() is dialog.button(QMessageBox.StandardButton.Cancel)
                QTest.mouseClick(dialog.button(choice), Qt.MouseButton.LeftButton)
                wait_until(lambda: controller._pending_action is None)

            def scenario():
                try:
                    assert controller.window.isVisible()
                    editor = controller.window.config_editor
                    configure_user(editor, token="")
                    editor.global_form.set_value(("proxy",), "http://localhost:8080")
                    save_results = []
                    editor.save_finished.connect(save_results.append)

                    trigger_exit(QMessageBox.StandardButton.Cancel)
                    assert not controller.window._allow_close
                    assert editor.has_unsaved_changes()
                    assert save_results == []

                    trigger_exit(QMessageBox.StandardButton.Save)
                    assert len(save_results) == 1
                    assert not save_results[0].success
                    assert save_results[0].issues[0].path == ("credentials", "token")
                    assert not controller.window._allow_close
                    assert not constants.CONFIG_FILE.exists()

                    trigger_exit(QMessageBox.StandardButton.Discard)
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


def test_repeated_exit_request_does_not_open_a_second_dialog(tmp_path: Path) -> None:
    _run_scenario(
        tmp_path,
        """
        def scenario():
            try:
                editor = controller.window.config_editor
                editor.select_globals()
                editor.global_form.set_value(("proxy",), "http://localhost:8080")
                controller.exit_app(source="window")
                dialog = controller._confirmation_dialog
                assert isinstance(dialog, QMessageBox)
                wait_until(dialog.isVisible)

                controller.exit_app(source="tray")
                assert controller._confirmation_dialog is dialog
                assert controller.app.activeModalWidget() is dialog
                assert controller._pending_action == "exit"

                QTest.mouseClick(dialog.button(QMessageBox.StandardButton.Cancel), Qt.MouseButton.LeftButton)
                wait_until(lambda: controller._pending_action is None)
                assert controller._exit_source == "event_loop"
                assert not controller.window._allow_close

                controller.exit_app(source="cleanup")
                dialog = controller._confirmation_dialog
                assert isinstance(dialog, QMessageBox)
                wait_until(dialog.isVisible)
                QTest.mouseClick(dialog.button(QMessageBox.StandardButton.Discard), Qt.MouseButton.LeftButton)
                wait_until(lambda: controller._exit_source == "cleanup")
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
        """,
    )


def test_start_save_completes_before_runtime_start_and_blocks_other_intents(tmp_path: Path) -> None:
    _run_scenario(
        tmp_path,
        """
        def scenario():
            release = None
            try:
                controller.window.show_main_window()
                editor = controller.window.config_editor
                configure_user(editor, token="")
                save_results = []
                editor.save_finished.connect(save_results.append)
                starts = []
                controller.runtime.start = lambda: starts.append("start") or True
                controller.updater._state = "ready"
                installs = []
                state_emissions = []
                controller.updater.install = lambda: installs.append("install")
                controller.updater.emit_current_state = lambda: state_emissions.append("emit")

                controller.start_runtime()
                wait_until(lambda: not editor.is_saving)
                assert len(save_results) == 1
                assert not save_results[-1].success
                assert starts == []
                assert controller._pending_action is None

                editor.user_detail_card.set_value(("credentials", "token"), "test-token")
                save_started, release = hold_next_save()
                controller.start_runtime()
                wait_until(save_started.is_set)
                assert editor.is_saving
                assert starts == []
                controller.start_runtime()
                assert controller._pending_action == "start"
                assert len(save_results) == 1
                controller.exit_app(source="start_save_busy")
                assert controller._exit_source == "event_loop"
                controller._install_update()
                assert installs == []
                assert state_emissions == ["emit"]

                release.set()
                wait_until(lambda: not editor.is_saving and len(save_results) == 2)
                assert save_results[-1].success
                assert starts == ["start"]
                assert controller._pending_action is None
                controller.exit_app(source="cleanup")
                assert controller._exit_source == "cleanup"
            except BaseException:
                if release is not None:
                    release.set()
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
        assert not any(record["level"].no >= 40 for record in messages)
        logger.complete()
        """,
    )


def test_manual_save_rejects_exit_and_update_until_worker_finishes(tmp_path: Path) -> None:
    _run_scenario(
        tmp_path,
        """
        def scenario():
            release = None
            try:
                controller.window.show_main_window()
                editor = controller.window.config_editor
                configure_user(editor)
                editor.global_form.set_value(("proxy",), "http://localhost:8080")
                controller.updater._state = "ready"
                installs = []
                state_emissions = []
                controller.updater.install = lambda: installs.append("install")
                controller.updater.emit_current_state = lambda: state_emissions.append("emit")
                save_started, release = hold_next_save()

                controller.save_config()
                wait_until(save_started.is_set)
                assert editor.is_saving
                controller.exit_app(source="manual_save_busy")
                assert controller._exit_source == "event_loop"
                controller._install_update()
                assert installs == []
                assert state_emissions == ["emit"]

                release.set()
                wait_until(lambda: not editor.is_saving)
                assert controller._exit_source == "event_loop"
                assert controller._pending_action is None
                controller.exit_app(source="cleanup")
                assert controller._exit_source == "cleanup"
            except BaseException:
                if release is not None:
                    release.set()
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
        """,
    )


def test_update_install_waits_for_async_save_then_preapproves_restart(tmp_path: Path) -> None:
    _run_scenario(
        tmp_path,
        """
        def scenario():
            release = None
            try:
                controller.window.show_main_window()
                editor = controller.window.config_editor
                configure_user(editor)
                editor.global_form.set_value(("proxy",), "http://localhost:8080")
                controller.updater._state = "ready"
                installs = []

                def install():
                    installs.append("install")
                    controller.updater._state = "applying"

                controller.updater.install = install
                save_started, release = hold_next_save()
                controller._install_update()
                assert installs == []
                assert controller._pending_action == "update"
                dialog = controller._confirmation_dialog
                assert isinstance(dialog, QMessageBox)
                wait_until(dialog.isVisible)
                QTest.mouseClick(dialog.button(QMessageBox.StandardButton.Save), Qt.MouseButton.LeftButton)
                wait_until(save_started.is_set)
                assert editor.is_saving
                assert installs == []

                release.set()
                wait_until(lambda: not editor.is_saving and installs == ["install"])
                assert controller._pending_action is None
                assert controller._update_exit_preapproved
                controller.exit_app(source="update_restart")
                assert controller._exit_source == "update_restart"
                assert not controller._update_exit_preapproved
            except BaseException:
                if release is not None:
                    release.set()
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
        """,
    )


def test_update_install_accepts_explicit_discard(tmp_path: Path) -> None:
    _run_scenario(
        tmp_path,
        """
        def scenario():
            try:
                controller.window.show_main_window()
                editor = controller.window.config_editor
                editor.global_form.set_value(("proxy",), "http://localhost:8080")
                controller.updater._state = "ready"
                installs = []

                def install():
                    installs.append("install")
                    controller.updater._state = "applying"

                controller.updater.install = install
                controller._install_update()
                assert installs == []
                dialog = controller._confirmation_dialog
                assert isinstance(dialog, QMessageBox)
                QTest.mouseClick(dialog.button(QMessageBox.StandardButton.Discard), Qt.MouseButton.LeftButton)
                wait_until(lambda: installs == ["install"])
                assert editor.has_unsaved_changes()
                assert controller._update_exit_preapproved
                controller.exit_app(source="update_restart")
                assert controller._exit_source == "update_restart"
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
        """,
    )
