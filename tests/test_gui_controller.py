import collections
import contextlib
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from textwrap import dedent
from typing import BinaryIO

import pytest

_READY = "@@ready@@"
_RESULT = "@@result@@"

_WORKER = r"""
import json
import shutil
import struct
import sys
import threading
import traceback
import zlib
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

import app.const as constants

root = Path(sys.argv[1])
constants.DATA_DIR = root / "data"
constants.LOGS_DIR = root / "logs"
constants.TEMPLATES_DIR = constants.DATA_DIR / "templates"
constants.UPDATES_DIR = constants.DATA_DIR / "updates"
constants.CONFIG_FILE = constants.DATA_DIR / "config.json"
constants.CONFIG_SCHEMA_FILE = constants.DATA_DIR / ".config.schema.json"
for path in (constants.DATA_DIR, constants.LOGS_DIR, constants.TEMPLATES_DIR, constants.UPDATES_DIR):
    path.mkdir(parents=True)

from app.config import Config
import app.gui.config.editor as editor_module
from app.gui.config.persistence import save_session as original_save_session
import app.gui.controller as controller_module
from app.gui.controller import Controller
from app.gui.state import GUIState
from app.i18n import lang
from app.log import logger

_real_qapplication = controller_module.QApplication


def _shared_qapplication(*args, **kwargs):
    # The Qt application singleton outlives each Controller; production creates it once too.
    instance = QApplication.instance()
    if instance is None:
        return _real_qapplication(*args, **kwargs)
    return instance


controller_module.QApplication = _shared_qapplication
QSystemTrayIcon.isSystemTrayAvailable = staticmethod(lambda: False)

messages = []
logger.add(lambda message: messages.append(message.record), diagnose=False, backtrace=False)


class Scheduler:
    def __init__(self):
        self._timers = []

    def __call__(self, delay, callback):
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(callback)
        timer.start(delay)
        self._timers.append(timer)

    def cancel(self):
        for timer in self._timers:
            try:
                timer.stop()
                timer.deleteLater()
            except RuntimeError:
                pass
        self._timers.clear()


schedule = Scheduler()
checks = []
_releases = []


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
    started = threading.Event()
    release = threading.Event()
    _releases.append(release)

    def held_save(session, *, config_file, templates_dir):
        started.set()
        if not release.wait(10):
            raise TimeoutError("test did not release held save")
        return original_save_session(session, config_file=config_file, templates_dir=templates_dir)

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


def assert_no_errors():
    assert not any(record["level"].no >= 40 for record in messages)


def watch_saves(editor):
    results = []
    editor.save_finished.connect(results.append)
    return results


def mark_unsaved(editor):
    editor.global_form.set_value(("proxy",), "http://localhost:8080")


def _show_editor(controller):
    controller.window.show_main_window()
    controller.app.processEvents()
    return controller.window.config_editor


def _stub_updater(controller):
    controller.updater._state = "ready"
    installs = []
    emissions = []

    def install():
        installs.append("install")
        controller.updater._state = "applying"

    controller.updater.install = install
    controller.updater.emit_current_state = lambda: emissions.append("emit")
    return installs, emissions


def _run_controller(controller):
    schedule(5000, lambda: controller.app.exit(3))
    try:
        controller.run()
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("Controller.run must exit")
    logger.complete()


def _run_scenario(controller, scenario):
    def guarded():
        try:
            scenario()
        except BaseException:
            traceback.print_exc()
            controller.app.exit(2)

    schedule(50, guarded)
    _run_controller(controller)


def _reset_state():
    shutil.rmtree(constants.DATA_DIR, ignore_errors=True)
    for path in (constants.DATA_DIR, constants.TEMPLATES_DIR, constants.UPDATES_DIR):
        path.mkdir(parents=True)
    Config._cache = None
    GUIState._instance = None
    lang.set_language(None)
    messages.clear()
    checks.clear()
    _releases.clear()
    editor_module.save_session = original_save_session


def _teardown(controller):
    schedule.cancel()
    for release in _releases:
        release.set()
    _releases.clear()
    editor_module.save_session = original_save_session

    editor = controller.window.config_editor
    try:
        editor.finish_pending_save()
    except Exception:
        traceback.print_exc()

    try:
        controller.app.aboutToQuit.disconnect(controller.save_gui_state)
    except (RuntimeError, TypeError):
        pass
    for timer in (controller._update_timer, controller._initial_update_timer):
        try:
            timer.stop()
            timer.deleteLater()
        except RuntimeError:
            pass
    try:
        controller.window.allow_exit()
        controller.window.close()
    except RuntimeError:
        pass

    controller.runtime.stop()
    controller.runtime.join(timeout=10)
    controller.bridge.stop()
    try:
        if controller._instance_lock.isLocked():
            controller._instance_lock.unlock()
    except RuntimeError:
        pass
    for widget in (controller.window, controller.tray):
        try:
            widget.deleteLater()
        except RuntimeError:
            pass

    app = controller.app
    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    logger.complete()


def _run(script):
    _reset_state()
    controller = Controller()
    controller.updater._state = "idle"
    controller.updater.check = lambda *, notify_errors: checks.append(notify_errors)
    controller.updater.cleanup_old_helpers = lambda: None

    namespace = {
        "__name__": "__scenario__",
        "controller": controller,
        "checks": checks,
        "messages": messages,
        "constants": constants,
        "Config": Config,
        "lang": lang,
        "logger": logger,
        "QTest": QTest,
        "Qt": Qt,
        "QMessageBox": QMessageBox,
        "traceback": traceback,
        "schedule": schedule,
        "configure_user": configure_user,
        "hold_next_save": hold_next_save,
        "wait_until": wait_until,
        "assert_no_errors": assert_no_errors,
        "watch_saves": watch_saves,
        "mark_unsaved": mark_unsaved,
        "show_editor": lambda: _show_editor(controller),
        "stub_updater": lambda: _stub_updater(controller),
        "run_controller": lambda: _run_controller(controller),
        "run_scenario": lambda scenario: _run_scenario(controller, scenario),
    }
    error = None
    try:
        exec(compile(script, "<scenario>", "exec"), namespace)
    except BaseException:
        error = traceback.format_exc()
    finally:
        if controller is not None:
            try:
                _teardown(controller)
            except BaseException:
                teardown_error = traceback.format_exc()
                error = f"{error}\n--- teardown failed ---\n{teardown_error}" if error else teardown_error
    return error


def _respond(payload):
    sys.stdout.write("@@result@@" + json.dumps(payload) + "\n")
    sys.stdout.flush()


sys.stdout.write("@@ready@@\n")
sys.stdout.flush()

for raw in iter(sys.stdin.buffer.readline, b""):
    try:
        script = json.loads(raw.decode("utf-8"))["script"]
        error = _run(script)
    except BaseException:
        error = traceback.format_exc()
    _respond({"ok": error is None, "error": error or ""})
"""


class _Channel:
    """One worker process' response queue and bounded diagnostics buffer."""

    def __init__(self) -> None:
        self.results: queue.Queue[str | None] = queue.Queue()
        self.lines: collections.deque[str] = collections.deque(maxlen=200)
        self.lock = threading.Lock()

    def remember(self, line: str) -> None:
        with self.lock:
            self.lines.append(line)

    def diagnostics(self) -> str:
        with self.lock:
            return "\n".join(self.lines)


class _ScenarioRunner:
    """Run scenarios in one warm interpreter while rebuilding Controller state per scenario."""

    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._channel: _Channel | None = None
        self._roots: list[Path] = []

    def run(self, script: str) -> None:
        self._ensure_started()
        process = self._process
        channel = self._channel
        assert process is not None
        assert process.stdin is not None
        assert channel is not None
        request = json.dumps({"script": dedent(script)}, ensure_ascii=False).encode("utf-8") + b"\n"
        try:
            process.stdin.write(request)
            process.stdin.flush()
        except OSError:
            self._discard_process()
            raise AssertionError("scenario worker exited before accepting the scenario") from None
        payload = self._wait_payload(channel)
        if not payload["ok"]:
            diagnostics = channel.diagnostics()
            self._discard_process()
            raise AssertionError(f"{payload['error']}\n--- worker output ---\n{diagnostics}")

    def close(self) -> None:
        self._discard_process()
        for root in self._roots:
            shutil.rmtree(root, ignore_errors=True)
        self._roots.clear()

    def _ensure_started(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        self._discard_process()
        root = Path(tempfile.mkdtemp(prefix="wplace-gui-controller-"))
        self._roots.append(root)
        channel = _Channel()
        process = subprocess.Popen(  # noqa: S603 - Fixed interpreter and worker source; no shell or external input.
            [sys.executable, "-c", _WORKER, str(root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=Path(__file__).resolve().parent.parent,
            env=os.environ | {"QT_QPA_PLATFORM": "offscreen"},
        )
        self._process = process
        self._channel = channel
        assert process.stdout is not None
        assert process.stderr is not None
        threading.Thread(target=self._pump_stdout, args=(channel, process.stdout), daemon=True).start()
        threading.Thread(target=self._pump_stderr, args=(channel, process.stderr), daemon=True).start()
        self._wait_ready(channel)

    def _wait_ready(self, channel: _Channel) -> None:
        while True:
            item = self._next_line(channel, timeout=60)
            if item == _READY:
                return

    def _next_line(self, channel: _Channel, timeout: float) -> str:
        try:
            item = channel.results.get(timeout=timeout)
        except queue.Empty:
            diagnostics = channel.diagnostics()
            self._discard_process()
            raise AssertionError(f"scenario worker did not respond in {timeout:.0f}s\n{diagnostics}") from None
        if item is None:
            diagnostics = channel.diagnostics()
            self._discard_process()
            raise AssertionError(f"scenario worker exited unexpectedly\n{diagnostics}")
        return item

    def _wait_payload(self, channel: _Channel) -> dict[str, object]:
        item = self._next_line(channel, timeout=30)
        if item == _READY:
            self._discard_process()
            raise AssertionError(f"scenario worker returned an unexpected handshake\n{channel.diagnostics()}")
        payload = json.loads(item)
        assert isinstance(payload, dict)
        return payload

    @staticmethod
    def _pump_stdout(channel: _Channel, stream: BinaryIO) -> None:
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line == _READY:
                channel.results.put(_READY)
            elif line.startswith(_RESULT):
                channel.results.put(line[len(_RESULT) :])
            else:
                channel.remember(f"stdout: {line}")
        channel.results.put(None)

    @staticmethod
    def _pump_stderr(channel: _Channel, stream: BinaryIO) -> None:
        for raw in iter(stream.readline, b""):
            channel.remember(f"stderr: {raw.decode('utf-8', errors='replace').rstrip()}")

    def _discard_process(self) -> None:
        process, self._process = self._process, None
        self._channel = None
        if process is None:
            return
        if process.poll() is None:
            process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=10)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


@pytest.fixture(scope="module")
def scenario_runner() -> Iterator[_ScenarioRunner]:
    runner = _ScenarioRunner()
    try:
        yield runner
    finally:
        runner.close()


def test_first_run_checks_updates_from_controller_run(scenario_runner: _ScenarioRunner) -> None:
    scenario_runner.run(
        """
        def check_updates(*, notify_errors):
            checks.append(notify_errors)
            controller.exit_app(source="startup_check")

        controller.updater.check = check_updates
        controller._initial_update_timer.setInterval(0)
        run_controller()
        assert checks == [False]
        assert not constants.CONFIG_FILE.exists()
        assert_no_errors()
        """,
    )


def test_saved_preferences_control_pending_update_checks(scenario_runner: _ScenarioRunner) -> None:
    scenario_runner.run(
        """
        editor = show_editor()
        assert controller.window.isVisible()
        assert not constants.CONFIG_FILE.exists()
        configure_user(editor)
        save_results = watch_saves(editor)
        save_button = controller.window._tool_rows[0].save_btn

        controller._initial_update_timer.setInterval(60000)
        controller._sync_auto_update_checks()
        assert controller._update_timer.isActive()
        assert controller._initial_update_timer.isActive()
        assert_no_errors()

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
        """,
    )


@pytest.mark.parametrize(
    ("source", "language", "button_labels"),
    [
        ("window", "zh_CN", ("\u4fdd\u5b58", "\u4e0d\u4fdd\u5b58", "\u53d6\u6d88")),
        ("tray", "en_US", ("Save", "Discard", "Cancel")),
    ],
)
def test_exit_actions_log_cancelled_failed_save_and_completed_exit(
    scenario_runner: _ScenarioRunner, source: str, language: str, button_labels: tuple[str, str, str]
) -> None:
    scenario_runner.run(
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
                assert controller.window.isVisible()
                editor = controller.window.config_editor
                configure_user(editor, token="")
                mark_unsaved(editor)
                save_results = watch_saves(editor)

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

            run_scenario(scenario)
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


def test_repeated_exit_request_does_not_open_a_second_dialog(scenario_runner: _ScenarioRunner) -> None:
    scenario_runner.run(
        """
        def scenario():
            editor = controller.window.config_editor
            editor.select_globals()
            mark_unsaved(editor)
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

        run_scenario(scenario)
        """,
    )


def test_start_save_completes_before_runtime_start_and_blocks_other_intents(scenario_runner: _ScenarioRunner) -> None:
    scenario_runner.run(
        """
        def scenario():
            editor = show_editor()
            configure_user(editor, token="")
            save_results = watch_saves(editor)
            starts = []
            controller.runtime.start = lambda: starts.append("start") or True
            installs, emissions = stub_updater()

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
            assert emissions == ["emit"]

            release.set()
            wait_until(lambda: not editor.is_saving and len(save_results) == 2)
            assert save_results[-1].success
            assert starts == ["start"]
            assert controller._pending_action is None
            controller.exit_app(source="cleanup")
            assert controller._exit_source == "cleanup"

        run_scenario(scenario)
        assert_no_errors()
        """,
    )


def test_manual_save_rejects_exit_and_update_until_worker_finishes(scenario_runner: _ScenarioRunner) -> None:
    scenario_runner.run(
        """
        def scenario():
            editor = show_editor()
            configure_user(editor)
            mark_unsaved(editor)
            installs, emissions = stub_updater()
            save_started, release = hold_next_save()

            controller.save_config()
            wait_until(save_started.is_set)
            assert editor.is_saving
            controller.exit_app(source="manual_save_busy")
            assert controller._exit_source == "event_loop"
            controller._install_update()
            assert installs == []
            assert emissions == ["emit"]

            release.set()
            wait_until(lambda: not editor.is_saving)
            assert controller._exit_source == "event_loop"
            assert controller._pending_action is None
            controller.exit_app(source="cleanup")
            assert controller._exit_source == "cleanup"

        run_scenario(scenario)
        """,
    )


def test_update_install_waits_for_async_save_then_preapproves_restart(scenario_runner: _ScenarioRunner) -> None:
    scenario_runner.run(
        """
        def scenario():
            editor = show_editor()
            configure_user(editor)
            mark_unsaved(editor)
            installs, _ = stub_updater()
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

        run_scenario(scenario)
        """,
    )


def test_update_install_accepts_explicit_discard(scenario_runner: _ScenarioRunner) -> None:
    scenario_runner.run(
        """
        def scenario():
            editor = show_editor()
            mark_unsaved(editor)
            installs, _ = stub_updater()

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

        run_scenario(scenario)
        """,
    )


def test_scenario_runner_isolates_state_between_runs(scenario_runner: _ScenarioRunner) -> None:
    scenario_runner.run(
        """
        from app.gui.state import GUIState

        editor = show_editor()
        configure_user(editor)
        lang.set_language("en_US")
        checks.append(True)
        saved = []
        editor.request_save(saved.append, show_message=False)
        wait_until(lambda: bool(saved))
        assert saved[-1].success
        assert constants.CONFIG_FILE.exists()
        GUIState.load().main_window.size = (640, 480)
        GUIState.save()
        logger.warning("isolation probe")
        save_started, release = hold_next_save()
        editor.request_save(saved.append, show_message=False)
        wait_until(save_started.is_set)
        assert editor.is_saving
        schedule(120, lambda: (constants.LOGS_DIR / "late-callback.txt").write_text("late", encoding="utf-8"))
        """
    )
    scenario_runner.run(
        """
        import app.gui.config.editor as editor_module
        from app.gui.config.persistence import save_session
        from app.gui.state import GUIState

        assert lang.get_language() == "zh_CN"
        assert checks == []
        assert not constants.CONFIG_FILE.exists()
        try:
            Config.load()
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("scenario runner must remove the previous config")
        assert GUIState.load().main_window.size is None
        assert editor_module.save_session is save_session
        assert not any("isolation probe" in record["message"] for record in messages)
        QTest.qWait(200)
        assert not (constants.LOGS_DIR / "late-callback.txt").exists()
        """
    )
