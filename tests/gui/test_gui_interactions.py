import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import anyio
import pytest
from PySide6.QtCore import QPoint, QPointF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QWidget
from qfluentwidgets import NavigationDisplayMode

import app.gui.runtime as runtime_module
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.forms.adapters import AreaAdapter
from app.gui.config.template import Area, AreaEditorDialog
from app.gui.config.template.image_selection_canvas import ImageSelectionCanvas
from app.gui.runtime import RuntimeState, TaskRuntime
from app.gui.shell import AppTrayIcon, MainWindow
from app.gui.state import GUIStateStore
from tests.config.gui.helpers import wait_for_editor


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


def _zoom_in(canvas: ImageSelectionCanvas, pos: QPoint, buttons: Qt.MouseButton = Qt.MouseButton.NoButton) -> None:
    anchor = QPointF(pos)
    wheel = QWheelEvent(
        anchor,
        canvas.mapToGlobal(anchor),
        QPoint(),
        QPoint(0, 120),
        buttons,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.ScrollUpdate,
        False,
    )
    QApplication.sendEvent(canvas, wheel)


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

        _zoom_in(canvas, QPoint(200, 150))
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


def test_area_canvas_bounds_zoom_pan_and_resize(qt_app: QApplication) -> None:
    canvas = ImageSelectionCanvas()
    canvas.resize(400, 300)
    canvas.show()
    try:
        image = QImage(100, 300, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.blue)
        canvas.set_pixels(image)
        # Zooming over the empty left margin must keep the narrow image centered.
        for _ in range(11):
            _zoom_in(canvas, QPoint(10, 150))
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(200, 150))
        assert canvas.selection() == (50, 150, 1, 1)

        # The image is taller than the view. Panning stops at its top edge.
        canvas.set_selection(None)
        QTest.mousePress(canvas, Qt.MouseButton.RightButton, pos=QPoint(5, 5))
        QTest.mouseRelease(canvas, Qt.MouseButton.RightButton, pos=QPoint(395, 295))
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(200, 1))
        assert canvas.selection() == (50, 0, 1, 1)

        canvas.set_selection(None)
        canvas.resize(740, 300)
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(370, 1))
        assert canvas.selection() == (50, 0, 1, 1)
    finally:
        canvas.close()
        canvas.deleteLater()
        qt_app.processEvents()


@pytest.mark.parametrize("capture", [False, True])
def test_wheel_during_pan_keeps_image_under_pointer(qt_app: QApplication, capture: bool) -> None:
    canvas = ImageSelectionCanvas(capture=capture)
    size = QSize(400, 300)
    canvas.resize(size.grownBy(canvas.contentsMargins()) if capture else size)
    canvas.show()
    try:
        image = QImage(size, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.blue)
        red = QColor(Qt.GlobalColor.red)
        image.setPixelColor(200, 150, red)
        canvas.set_pixels(image)
        canvas.zoom_by(2)
        area = (125, 85, 8, 8)
        canvas.set_selection(area)
        rendered = QImage(canvas.size(), QImage.Format.Format_ARGB32)
        start = (canvas.contentsRect() if capture else canvas.rect()).topLeft() + QPoint(201, 151)
        anchor = start + QPoint(12, 10)
        end = anchor + QPoint(-7, 8)
        right = Qt.MouseButton.RightButton
        QTest.mousePress(canvas, right, pos=start)
        QTest.mouseMove(canvas, anchor)
        _zoom_in(canvas, anchor, right)
        assert canvas.scale > 2
        QTest.mouseMove(canvas, end)
        canvas.render(rendered)
        assert rendered.pixelColor(end) == red

        _zoom_in(canvas, end, right)
        QTest.mouseRelease(canvas, right, pos=end)
        canvas.render(rendered)
        assert rendered.pixelColor(end) == red
        assert canvas.selection() == area
    finally:
        canvas.close()
        canvas.deleteLater()
        qt_app.processEvents()


def test_capture_canvas_edits_in_source_pixels(qt_app: QApplication) -> None:
    canvas = ImageSelectionCanvas(capture=True)
    canvas.resize(QSize(240, 180).grownBy(canvas.contentsMargins()))
    canvas.show()
    origin = canvas.contentsRect().topLeft()
    edits: list[Area | None] = []
    canvas.selection_changed.connect(lambda: edits.append(canvas.selection()))
    image = QImage(24, 18, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)

    def drag(start: QPoint, end: QPoint) -> None:
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=origin + start)
        QTest.mouseMove(canvas, origin + end)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=origin + end)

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
        # A plain click outside an active selection focuses without wiping it.
        canvas.set_selection((13, 5, 4, 4))
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=origin + QPoint(10, 10))
        assert canvas.selection() == (13, 5, 4, 4)
        QTest.keyClick(canvas, Qt.Key.Key_Escape)
        assert edits[-2:] == [(0, 0, 24, 18), None]
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=origin + QPoint(239, 179))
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
    canvas.resize(QSize(200, 200).grownBy(canvas.contentsMargins()))
    canvas.show()
    origin = canvas.contentsRect().topLeft()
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
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=origin + QPoint(99, 99))
        assert canvas.selection() is None
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=origin + QPoint(139, 139))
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


def test_capture_edges_remain_visible_and_interactive(qt_app: QApplication) -> None:
    canvas = ImageSelectionCanvas(capture=True)
    canvas.resize(240, 180)
    canvas.show()
    try:
        view = canvas.contentsRect()
        image = QImage(view.size(), QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.black)
        red, blue = QColor(Qt.GlobalColor.red), QColor(Qt.GlobalColor.blue)
        image.setPixelColor(image.rect().topLeft(), red)
        image.setPixelColor(image.rect().bottomRight(), blue)
        canvas.set_pixels(image)
        rendered = QImage(canvas.size(), QImage.Format.Format_ARGB32)
        canvas.render(rendered)
        assert rendered.pixelColor(view.topLeft()) == red
        assert rendered.pixelColor(view.bottomRight()) == blue

        canvas.zoom_by(2)
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=view.bottomRight() + QPoint(1, 0))
        assert canvas.selection() is None
        canvas.focus_area(None)
        canvas.set_selection((0, 0, image.width(), image.height()))
        # The corner handle straddles the image boundary, including its outer half.
        handle = view.topLeft() - QPoint(2, 2)
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=handle)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=handle + QPoint(5, 6))
        assert canvas.selection() == (5, 6, image.width() - 5, image.height() - 6)

        canvas.set_selection(None)
        QTest.mousePress(canvas, Qt.MouseButton.RightButton, pos=view.topLeft())
        QTest.mouseRelease(canvas, Qt.MouseButton.RightButton, pos=canvas.rect().bottomRight())
        canvas.render(rendered)
        assert rendered.pixelColor(view.bottomRight()) == red
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=view.bottomRight())
        assert canvas.selection() == (0, 0, 1, 1)
    finally:
        canvas.close()
        canvas.deleteLater()
        qt_app.processEvents()


def test_area_editor_outside_click_replaces_existing_selection(qt_app: QApplication, tmp_path: Path) -> None:
    path = tmp_path / "original.png"
    _write_image(path, Qt.GlobalColor.red)
    host = QWidget()
    host.resize(960, 720)
    host.show()
    dialog = AreaEditorDialog(host, image_path=str(path), selected_area=(2, 3, 4, 5))
    try:
        dialog.show()
        qt_app.processEvents()
        canvas = dialog._canvas
        assert canvas.selection() == (2, 3, 4, 5)
        pos = QPoint(canvas.width() // 2 + 1, canvas.height() // 2 + 1)
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=pos)
        assert dialog.validate()
        assert dialog.result_area == (10, 10, 1, 1)
    finally:
        dialog.reject()
        dialog.deleteLater()
        host.close()
        host.deleteLater()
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


@pytest.mark.usefixtures("_isolated_config")
def test_empty_image_preview_opens_file_picker_from_config_editor(
    qt_app: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    selected_image = tmp_path / "selected.png"
    _write_image(selected_image, Qt.GlobalColor.green)
    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileName",
        lambda *_args, **_kwargs: (str(selected_image), ""),
    )

    editor = ConfigEditorWidget()
    editor.show()
    wait_for_editor(editor)
    editor._sidebar.add_user_btn.click()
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


@pytest.mark.usefixtures("_isolated_config")
@pytest.mark.parametrize("expanded", [False, True])
def test_main_window_restores_geometry_and_sidebar_only_once(
    qt_app: QApplication, tmp_path: Path, expanded: bool
) -> None:
    store = GUIStateStore(tmp_path / "gui_state.json")
    state = store.load()
    state.main_window.size = (1120, 740)
    state.main_window.sidebar_expanded = expanded
    store.save(state)
    state = store.load()
    window = MainWindow(
        QIcon(),
        window_state=state.main_window,
        latest_log_sequence=lambda: 0,
        on_start=lambda: None,
        on_stop=lambda: None,
        on_save=lambda: None,
        on_update=lambda: None,
        on_exit=lambda: None,
        on_show_release_notes=lambda _installed: None,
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
        window.config_editor.shutdown()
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
    async def failed_painter(_on_user_failed: Any, **_callbacks: object) -> bool:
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
    async def partially_failed_painter(on_user_failed: Any, **_callbacks: object) -> bool:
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
    async def wait_for_stop(_on_user_failed: Any, **_callbacks: object) -> None:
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
    async def complete(_on_user_failed: Any, **_callbacks: object) -> bool:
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
