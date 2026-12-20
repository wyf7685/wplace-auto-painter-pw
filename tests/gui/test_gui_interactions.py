import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import anyio
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QWidget

import app.gui.config.editor.widget as editor_module
import app.gui.runtime as runtime_module
from app.gui.config.area_editor_dialog import AreaEditorDialog
from app.gui.main_window import MainWindow
from app.gui.runtime import TaskRuntime
from app.gui.tray_icon import AppTrayIcon


@pytest.fixture
def qt_app() -> Iterator[QApplication]:
    app_instance = QApplication.instance()
    app = app_instance if isinstance(app_instance, QApplication) else QApplication([])
    yield app
    app.processEvents()


def _write_image(path: Path, color: Qt.GlobalColor) -> None:
    image = QImage(20, 20, QImage.Format.Format_ARGB32)
    image.fill(color)
    assert image.save(str(path))


def test_area_editor_resets_selection_when_image_changes(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    old_image = tmp_path / "old.png"
    new_image = tmp_path / "new.png"
    _write_image(old_image, Qt.GlobalColor.red)
    _write_image(new_image, Qt.GlobalColor.blue)

    host = QWidget()
    host.resize(900, 700)
    dialog = AreaEditorDialog(host, image_path=str(old_image), selected_area=(2, 3, 4, 5))
    try:
        dialog._image_label.set_image(str(new_image))

        assert dialog.validate()
        assert dialog.result_image_path == str(new_image)
        assert dialog.result_area is None
    finally:
        dialog.deleteLater()
        host.deleteLater()
        qt_app.processEvents()


def test_area_editor_rejects_invalid_replacement_image(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    old_image = tmp_path / "old.png"
    invalid_image = tmp_path / "invalid.txt"
    _write_image(old_image, Qt.GlobalColor.red)
    invalid_image.write_text("not an image", encoding="utf-8")

    host = QWidget()
    host.resize(900, 700)
    dialog = AreaEditorDialog(host, image_path=str(old_image), selected_area=(2, 3, 4, 5))
    try:
        dialog._image_label.set_image(str(invalid_image))

        assert not dialog.validate()
        assert dialog.result_image_path is None
        assert dialog.result_area is None
    finally:
        dialog.deleteLater()
        host.deleteLater()
        qt_app.processEvents()


def test_empty_image_preview_opens_file_picker_from_config_editor(
    qt_app: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(editor_module, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
    monkeypatch.setattr(editor_module, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    selected_image = tmp_path / "selected.png"
    _write_image(selected_image, Qt.GlobalColor.green)
    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileName",
        lambda *_args, **_kwargs: (str(selected_image), ""),
    )

    editor = editor_module.ConfigEditorWidget()
    editor.show()
    editor.finish_pending_operations()
    editor.add_user_btn.click()
    qt_app.processEvents()

    def choose_image(dialog: AreaEditorDialog) -> int:
        dialog.show()
        qt_app.processEvents()
        QTest.mouseClick(dialog._image_label, Qt.MouseButton.LeftButton)
        qt_app.processEvents()
        assert dialog.validate()
        return int(dialog.DialogCode.Accepted)

    monkeypatch.setattr(AreaEditorDialog, "exec", choose_image)
    try:
        button = editor.user_detail_card.adapters[("selected_area",)].action_button
        assert button is not None
        button.click()

        assert editor.user_detail_card.value(("_template_source",)) == str(selected_image)
        assert ("template", "file_id") not in editor.user_detail_card.adapters
        assert editor.user_detail_card.value(("template", "alias")) == selected_image.stem
    finally:
        editor.close()
        editor.deleteLater()
        qt_app.processEvents()


def test_main_window_loads_saved_geometry_only_once(
    qt_app: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(editor_module, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
    monkeypatch.setattr(editor_module, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    window = MainWindow(
        QIcon(),
        latest_log_sequence=lambda: 0,
        on_start=lambda: None,
        on_stop=lambda: None,
        on_save=lambda: None,
        on_update=lambda: None,
        on_exit=lambda: None,
    )
    load_count = 0

    def load_properties() -> None:
        nonlocal load_count
        load_count += 1

    monkeypatch.setattr(window, "_load_window_properties", load_properties)
    try:
        window.show_main_window()
        window.hide()
        window.show_main_window()
        qt_app.processEvents()

        assert load_count == 1
    finally:
        window.config_editor.finish_pending_operations()
        window.allow_exit()
        window.close()
        window.deleteLater()
        qt_app.processEvents()


def test_runtime_reports_failed_painter_as_error(
    qt_app: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failed_painter(_on_user_failed: Any = None) -> bool:
        return False

    monkeypatch.setattr(runtime_module, "run_painter", failed_painter)
    runtime = TaskRuntime()
    states: list[str] = []
    runtime.state_changed.connect(states.append)

    assert runtime.start()
    runtime.join(timeout=5)
    qt_app.processEvents()

    assert states == ["running", "error"]


def test_runtime_emits_user_failure_without_error_state(
    qt_app: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def partially_failed_painter(on_user_failed: Any = None) -> bool:
        assert on_user_failed is not None
        on_user_failed("failed-user")
        return True

    monkeypatch.setattr(runtime_module, "run_painter", partially_failed_painter)
    runtime = TaskRuntime()
    states: list[str] = []
    failed_users: list[str] = []
    runtime.state_changed.connect(states.append)
    runtime.user_failed.connect(failed_users.append)

    assert runtime.start()
    runtime.join(timeout=5)
    qt_app.processEvents()

    assert failed_users == ["failed-user"]
    assert states == ["running", "stopped"]


def test_runtime_stop_reserves_run_until_gui_completion(qt_app: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    async def wait_for_stop(_on_user_failed: Any) -> None:
        await anyio.sleep_forever()

    monkeypatch.setattr(runtime_module, "run_painter", wait_for_stop)
    runtime = TaskRuntime()
    states: list[str] = []
    runtime.state_changed.connect(states.append)
    assert runtime.start()
    runtime.stop()
    runtime.stop()
    runtime.join(timeout=5)
    assert runtime.is_running
    assert not runtime.start()
    qt_app.processEvents()
    assert states == ["running", "stopping", "stopped"]
    assert not runtime.is_running


def test_runtime_retry_and_restart_from_completion(qt_app: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    async def complete(_on_user_failed: Any) -> bool:
        return True

    def reject_start(_thread: threading.Thread) -> None:
        raise RuntimeError("Cannot start thread")

    monkeypatch.setattr(runtime_module, "run_painter", complete)
    runtime = TaskRuntime()
    states: list[str] = []

    def observe(state: str) -> None:
        states.append(state)
        if state == "stopped" and states.count("stopped") == 1:
            runtime.start()

    runtime.state_changed.connect(observe)
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", reject_start)
        assert not runtime.start()
    assert not runtime.is_running
    assert runtime.start()
    for _ in range(2):
        runtime.join(timeout=5)
        qt_app.processEvents()
    assert states == ["error", "running", "stopped", "running", "stopped"]
    assert not runtime.is_running


def test_tray_actions_follow_runtime_state(qt_app: QApplication) -> None:
    tray = AppTrayIcon(QIcon())
    tray.setup_menu(lambda: None, lambda: None, lambda: None, lambda: None)
    try:
        assert tray.start_action.isEnabled()
        assert not tray.stop_action.isEnabled()

        tray.set_runtime_state("running")
        assert not tray.start_action.isEnabled()
        assert tray.stop_action.isEnabled()

        tray.set_runtime_state("stopping")
        assert not tray.start_action.isEnabled()
        assert not tray.stop_action.isEnabled()
    finally:
        tray.deleteLater()
        qt_app.processEvents()
