import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal
from zipfile import ZipFile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import anyio
import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QIcon, QImage, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QWidget
from qfluentwidgets import NavigationDisplayMode

import app.gui.config.editor.widget as editor_module
import app.gui.runtime as runtime_module
from app.gui.config.forms.adapters import AreaAdapter
from app.gui.config.template import Area, AreaEditorDialog
from app.gui.config.template.image_selection_canvas import ImageSelectionCanvas
from app.gui.runtime import RunMode, RunRequest, RuntimeState, TaskRuntime
from app.gui.shell import AppTrayIcon, MainWindow
from app.gui.state import GUIStateStore
from app.wplace.album import AlbumConfig
from app.wplace.album.feedback import Feedback
from app.wplace.album.feedback.model import Event
from app.wplace.album.feedback.trace import start_run
from app.wplace.album.progress import AlbumStatus, RunPhase, UserRunSnapshot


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


def test_canvas_preserves_original_selection_across_view_changes(qt_app: QApplication, tmp_path: Path) -> None:
    path = str(tmp_path / "template.png")
    image = QImage(400, 300, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.blue)
    assert image.save(path)
    canvas = ImageSelectionCanvas()
    canvas.resize(400, 300)
    canvas.show()
    try:
        qt_app.processEvents()
        edits: list[Area | None] = []
        canvas.selection_changed.connect(lambda: edits.append(canvas.selection()))
        canvas.set_image(path)
        area = (360, 270, 40, 30)
        canvas.set_selection(area)
        assert canvas.selection() == area

        anchor = QPointF(200, 150)
        wheel = QWheelEvent(
            anchor,
            canvas.mapToGlobal(anchor),
            QPoint(),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.ScrollUpdate,
            False,
        )
        QApplication.sendEvent(canvas, wheel)
        assert canvas.selection() == area
        QTest.mousePress(canvas, Qt.MouseButton.RightButton, pos=QPoint(200, 150))
        QTest.mouseMove(canvas, QPoint(189, 139))
        QTest.mouseRelease(canvas, Qt.MouseButton.RightButton, pos=QPoint(189, 139))
        canvas.resize(406, 302)
        assert canvas.selection() == area
        assert not edits

        # Zoom about the center and pan by (-11, -11): the image origin is now (-31, -26).
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(189, 194))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(80, 85))
        assert edits == [(100, 100, 100, 100)]
        canvas.set_selection(None)
        assert canvas.selection() is None
        assert len(edits) == 1
    finally:
        canvas.close()
        canvas.deleteLater()
        qt_app.processEvents()


def test_capture_canvas_edits_in_source_pixels(qt_app: QApplication) -> None:
    canvas = ImageSelectionCanvas(capture=True)
    canvas.resize(240, 180)
    canvas.show()
    edits: list[Area | None] = []
    canvas.selection_changed.connect(lambda: edits.append(canvas.selection()))
    image = QImage(24, 18, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)

    def drag(start: QPoint, end: QPoint) -> None:
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(canvas, end)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=end)

    try:
        canvas.set_pixels(image)
        # Pixel interiors include both endpoints, even in a reverse drag.
        drag(QPoint(119, 97), QPoint(41, 25))
        assert edits == [(4, 2, 8, 8)]
        drag(QPoint(80, 60), QPoint(230, 170))
        assert canvas.selection() == (16, 10, 8, 8)
        drag(QPoint(160, 100), QPoint(130, 60))
        assert canvas.selection() == (13, 6, 11, 12)
        drag(QPoint(130, 120), QPoint(239, 90))
        assert canvas.selection() == (23, 6, 1, 12)
        QTest.keyClick(canvas, Qt.Key.Key_Right)
        assert len(edits) == 4
        QTest.keyClick(canvas, Qt.Key.Key_Up)
        QTest.keyClick(canvas, Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
        assert canvas.selection() == (13, 5, 1, 12)
        QTest.keyClick(canvas, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(canvas, Qt.Key.Key_Escape)
        assert edits[-2:] == [(0, 0, 24, 18), None]
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(239, 179))
        assert edits[-1] == (23, 17, 1, 1)
        canvas.set_pixels(image)
        assert canvas.selection() is None
        assert edits[-1] == (23, 17, 1, 1)
    finally:
        canvas.close()
        canvas.deleteLater()
        qt_app.processEvents()


def test_capture_canvas_keeps_virtual_focus_at_image_boundary(qt_app: QApplication) -> None:
    canvas = ImageSelectionCanvas(capture=True)
    canvas.resize(200, 200)
    canvas.show()
    requests: list[bool] = []
    canvas.image_requested.connect(lambda: requests.append(True))
    scales: list[float] = []
    canvas.view_changed.connect(lambda: scales.append(canvas.scale))
    try:
        placeholder = canvas.accessibleName()
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton)
        assert not requests
        assert not canvas.acceptDrops()
        image = QImage(100, 100, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.blue)
        canvas.set_pixels(image)
        canvas.set_marker((0, 0))
        canvas.focus_area((-5, -5, 10, 10))
        canvas.zoom_by(2)
        assert scales[-2:] == [20, 40]
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(99, 99))
        assert canvas.selection() is None
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(139, 139))
        assert canvas.selection() == (0, 0, 1, 1)
        canvas.focus_area(None)
        assert canvas.scale == 2
        assert canvas.selection() == (0, 0, 1, 1)
        canvas.set_pixels(QImage())
        assert canvas.selection() is None
        assert canvas.accessibleName() == placeholder
    finally:
        canvas.close()
        canvas.deleteLater()
        qt_app.processEvents()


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
        dialog._canvas.set_image(str(new_image))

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
        dialog._canvas.set_image(str(invalid_image))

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
        QTest.mouseClick(dialog._canvas, Qt.MouseButton.LeftButton)
        qt_app.processEvents()
        assert dialog.validate()
        return int(dialog.DialogCode.Accepted)

    monkeypatch.setattr(AreaEditorDialog, "exec", choose_image)
    try:
        adapter = editor.user_detail_card.adapters[("selected_area",)]
        assert isinstance(adapter, AreaAdapter)
        adapter.action_button.click()

        assert editor.user_detail_card.value(("_template_source",)) == str(selected_image)
        assert ("template", "file_id") not in editor.user_detail_card.adapters
        assert editor.user_detail_card.value(("template", "alias")) == selected_image.stem
    finally:
        editor.close()
        editor.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize("expanded", [False, True])
def test_main_window_restores_geometry_and_sidebar_only_once(
    qt_app: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    expanded: bool,
) -> None:
    store = GUIStateStore(tmp_path / "gui_state.json")
    state = store.load()
    state.main_window.size = (1120, 740)
    state.main_window.sidebar_expanded = expanded
    store.save(state)
    state = store.load()
    monkeypatch.setattr(editor_module, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
    monkeypatch.setattr(editor_module, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    window = MainWindow(
        QIcon(),
        window_state=state.main_window,
        latest_log_sequence=lambda: 0,
        on_start=lambda: None,
        on_stop=lambda: None,
        on_save=lambda: None,
        on_update=lambda: None,
        on_exit=lambda: None,
    )
    try:
        window.show_main_window()
        qt_app.processEvents()
        panel = window.navigationInterface.panel
        assert window.width() == 1120
        assert panel.displayMode == (NavigationDisplayMode.EXPAND if expanded else NavigationDisplayMode.COMPACT)

        window.navigationInterface.toggle()
        window.update_state()
        assert state.main_window.sidebar_expanded is not expanded
        panel.expandAni.setCurrentTime(panel.expandAni.duration())
        window.resize(1200, 760)
        window.hide()
        window.show_main_window()
        qt_app.processEvents()

        assert window.width() == 1200
        assert panel.displayMode == (NavigationDisplayMode.COMPACT if expanded else NavigationDisplayMode.EXPAND)
        window.update_state()
        store.save(state)
        assert store.load().main_window.sidebar_expanded is not expanded
    finally:
        window.config_editor.finish_pending_operations()
        window.allow_exit()
        window.close()
        window.deleteLater()
        qt_app.processEvents()


def _assert_runtime_states(states: list[RuntimeState], *expected: RuntimeState) -> None:
    # StrEnum equality alone would let a plain string cross the signal boundary.
    for actual, wanted in zip(states, expected, strict=True):
        assert actual is wanted


def test_runtime_reports_failed_painter_as_error(
    qt_app: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failed_painter(_on_user_failed: Any = None, **_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(runtime_module, "run_painter", failed_painter)
    runtime = TaskRuntime()
    states: list[RuntimeState] = []
    runtime.state_changed.connect(states.append)

    assert runtime.start()
    runtime.join(timeout=5)
    qt_app.processEvents()

    _assert_runtime_states(states, RuntimeState.RUNNING, RuntimeState.ERROR)


def test_runtime_emits_user_failure_without_error_state(
    qt_app: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def partially_failed_painter(on_user_failed: Any = None, **_kwargs: Any) -> bool:
        assert on_user_failed is not None
        on_user_failed("failed-user")
        return True

    monkeypatch.setattr(runtime_module, "run_painter", partially_failed_painter)
    runtime = TaskRuntime()
    states: list[RuntimeState] = []
    failed_users: list[str] = []
    runtime.state_changed.connect(states.append)
    runtime.user_failed.connect(failed_users.append)

    assert runtime.start()
    runtime.join(timeout=5)
    qt_app.processEvents()

    assert failed_users == ["failed-user"]
    _assert_runtime_states(states, RuntimeState.RUNNING, RuntimeState.STOPPED)


def test_runtime_stop_reserves_run_until_gui_completion(qt_app: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    async def wait_for_stop(_on_user_failed: Any, **_kwargs: Any) -> None:
        await anyio.sleep_forever()

    monkeypatch.setattr(runtime_module, "run_painter", wait_for_stop)
    runtime = TaskRuntime()
    states: list[RuntimeState] = []
    runtime.state_changed.connect(states.append)
    assert runtime.start()
    runtime.stop()
    runtime.stop()
    runtime.join(timeout=5)
    assert runtime.is_running
    assert not runtime.start()
    qt_app.processEvents()
    _assert_runtime_states(states, RuntimeState.RUNNING, RuntimeState.STOPPING, RuntimeState.STOPPED)
    assert not runtime.is_running


def test_runtime_retry_and_restart_from_completion(qt_app: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    async def complete(_on_user_failed: Any, **_kwargs: Any) -> bool:
        return True

    def reject_start(_thread: threading.Thread) -> None:
        raise RuntimeError("Cannot start thread")

    monkeypatch.setattr(runtime_module, "run_painter", complete)
    runtime = TaskRuntime()
    states: list[RuntimeState] = []

    def observe(state: RuntimeState) -> None:
        states.append(state)
        if state is RuntimeState.STOPPED and states.count(RuntimeState.STOPPED) == 1:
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
    _assert_runtime_states(
        states,
        RuntimeState.ERROR,
        RuntimeState.RUNNING,
        RuntimeState.STOPPED,
        RuntimeState.RUNNING,
        RuntimeState.STOPPED,
    )
    assert not runtime.is_running


@pytest.mark.parametrize("mode", list(RunMode))
def test_run_request_parses_mode_as_enum(mode: RunMode) -> None:
    album = None if mode is RunMode.PAINT else AlbumConfig()
    request = RunRequest.model_validate({"mode": mode.value, "album": album})
    assert request.mode is mode


@pytest.mark.parametrize("mode", [RunMode.ALBUM, "album_once", RunMode.COMBINED])
def test_runtime_dispatch_and_stale_progress(
    qt_app: QApplication, monkeypatch: pytest.MonkeyPatch, mode: RunMode | Literal["album_once"]
) -> None:
    runtime = TaskRuntime()
    snapshots: list[UserRunSnapshot] = []
    runtime.progress.connect(snapshots.append)
    received: list[tuple[str, int, bool]] = []
    entered = threading.Event()
    release = threading.Event()

    async def album(config: AlbumConfig, *, once: bool, on_progress: Any, **_kwargs: Any) -> bool:
        entered.set()
        await anyio.to_thread.run_sync(release.wait, 3)
        received.append(("album", config.min_energy, once))
        on_progress(UserRunSnapshot(identifier="current", phase=RunPhase.ALBUM))
        return True

    async def combined(_failed: Any, *, album: AlbumConfig, on_progress: Any) -> bool:
        entered.set()
        await anyio.to_thread.run_sync(release.wait, 3)
        received.append(("combined", album.min_energy, False))
        on_progress(UserRunSnapshot(identifier="current", phase=RunPhase.PAINTING))
        return True

    monkeypatch.setattr(runtime_module, "run_album", album)
    monkeypatch.setattr(runtime_module, "run_painter", combined)
    config = AlbumConfig(min_energy=77)
    assert runtime.start(RunRequest(mode=mode, album=config))
    try:
        assert entered.wait(3)
        config.min_energy = 1
        runtime._progress.emit(
            0,
            UserRunSnapshot(
                identifier="stale",
                phase=RunPhase.ALBUM,
                album_status=AlbumStatus.NOT_JOINED,
                album_cycle_completed=True,
            ),
        )
    finally:
        release.set()
        runtime.join(timeout=5)
    qt_app.processEvents()
    assert received == [("combined" if mode is RunMode.COMBINED else "album", 77, mode == "album_once")]
    assert [value.identifier for value in snapshots] == ["current"]
    assert runtime.state is RuntimeState.STOPPED


@pytest.mark.parametrize("outcome", ["run_cancelled", "run_failed", "run_finished"])
def test_combined_run_ends_before_first_cycle(
    qt_app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    runtime = TaskRuntime()
    entered = threading.Event()
    sink = Feedback(tmp_path / "feedback", lambda _: None)
    archive = tmp_path / "summary.zip"

    async def combined(*_args: Any, **_kwargs: Any) -> bool:
        start_run(2)
        entered.set()
        if outcome == "run_cancelled":
            await anyio.sleep_forever()
        return outcome == "run_finished"

    monkeypatch.setattr(runtime_module, "run_painter", combined)
    runtime.feedback = sink
    try:
        sink.set_enabled(True)
        assert runtime.start(RunRequest(mode=RunMode.COMBINED, album=AlbumConfig()))
        assert entered.wait(3)
        if outcome == "run_cancelled":
            runtime.stop()
        runtime.join(timeout=5)
        qt_app.processEvents()
        sink.export(archive)
    finally:
        runtime.stop()
        runtime.join(timeout=5)
        sink.close()
    with ZipFile(archive) as package:
        start, end = [Event.model_validate_json(row) for row in package.read("events.jsonl").splitlines()]
    assert start.accounts == 2
    assert end.run_id == start.run_id
    assert (end.event, end.accounts, end.cycles) == (outcome, 0, 0)
    assert end.duration_ms == end.run_elapsed_ms


def test_tray_actions_follow_runtime_state(qt_app: QApplication) -> None:
    tray = AppTrayIcon(QIcon())
    tray.setup_menu(lambda: None, lambda: None, lambda: None, lambda: None)
    try:
        assert tray.start_action.isEnabled()
        assert not tray.stop_action.isEnabled()

        tray.set_runtime_state(RuntimeState.RUNNING)
        assert not tray.start_action.isEnabled()
        assert tray.stop_action.isEnabled()

        tray.set_runtime_state(RuntimeState.STOPPING)
        assert not tray.start_action.isEnabled()
        assert not tray.stop_action.isEnabled()
    finally:
        tray.deleteLater()
        qt_app.processEvents()
