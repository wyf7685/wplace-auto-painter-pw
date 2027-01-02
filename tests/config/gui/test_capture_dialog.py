from collections.abc import Iterable, Iterator
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import pytest
from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QWidget
from qfluentwidgets import PrimaryPushButton

from app.gui.capture import CaptureDialog, clipboard, positions
from app.gui.capture.jobs import Export
from app.gui.widgets import ConfirmDialog
from app.i18n import LocalizedText, lang, tr, tr_lazy
from app.wplace import capture
from tests.config.gui.helpers import make_shared_template, wait_until


@pytest.fixture
def dialog(tmp_path: Path) -> Iterator[CaptureDialog]:
    app = QApplication.instance() or QApplication([])
    host = QWidget()
    host.resize(1000, 720)
    host.show()
    box = CaptureDialog(host, tmp_path)
    box.show()
    app.processEvents()
    try:
        yield box
    finally:
        box.reject()
        assert QThreadPool.globalInstance().waitForDone(5000)
        box.deleteLater()
        host.close()
        host.deleteLater()
        app.processEvents()


def _open_file(box: CaptureDialog, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    box.source.setCurrentItem("file")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
    box.browse.click()
    wait_until(lambda: box.frame is not None)


class _ClipboardBusy(Exception):
    winerror = 5


@pytest.fixture
def windows_clipboard(dialog: CaptureDialog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    _open_file(dialog, make_shared_template(tmp_path), monkeypatch)
    dialog.panel.select_all.click()
    backend = Mock(error=_ClipboardBusy, CF_UNICODETEXT=13)
    backend.GetClipboardSequenceNumber.return_value = 42
    monkeypatch.setattr(clipboard, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(clipboard, "QApplication", SimpleNamespace(platformName=lambda: "windows"))
    monkeypatch.setattr(clipboard, "win32clipboard", backend, raising=False)
    monkeypatch.setattr(clipboard, "ERROR_ACCESS_DENIED", _ClipboardBusy.winerror, raising=False)
    return backend


def test_only_latest_coordinate_is_copied_after_contention(dialog: CaptureDialog, windows_clipboard: Mock) -> None:
    panel = dialog.panel
    windows_clipboard.OpenClipboard.side_effect = [_ClipboardBusy(), _ClipboardBusy(), None]
    windows_clipboard.GetClipboardData.return_value = panel.end.text()
    panel.copy_start.click()
    panel.copy_end.click()
    assert dialog.status.text() != tr("capture.copied")
    wait_until(lambda: dialog.status.text() == tr("capture.copied"))
    windows_clipboard.SetClipboardText.assert_called_once_with(panel.end.text(), windows_clipboard.CF_UNICODETEXT)
    windows_clipboard.CloseClipboard.assert_called_once()


@pytest.mark.parametrize("newer_copy", [False, True])
def test_failed_copy_preserves_other_clipboard_contents(
    dialog: CaptureDialog, windows_clipboard: Mock, newer_copy: bool
) -> None:
    windows_clipboard.OpenClipboard.side_effect = _ClipboardBusy()
    dialog.panel.copy_start.click()
    if newer_copy:
        windows_clipboard.GetClipboardSequenceNumber.return_value = 43
        windows_clipboard.OpenClipboard.side_effect = None
    wait_until(lambda: dialog.status.text() == tr("capture.copy_failed"))
    windows_clipboard.EmptyClipboard.assert_not_called()
    if newer_copy:
        windows_clipboard.CloseClipboard.assert_called_once()


def test_copy_checks_text_before_reporting_success(dialog: CaptureDialog, windows_clipboard: Mock) -> None:
    windows_clipboard.GetClipboardData.return_value = dialog.panel.start.text()
    dialog.panel.copy_start.click()
    assert dialog.status.text() == tr("capture.copied")
    dialog.panel.copy_end.click()
    assert dialog.status.text() == tr("capture.copy_failed")
    assert windows_clipboard.CloseClipboard.call_count == 2


def test_qt_copy_checks_clipboard_contents(
    dialog: CaptureDialog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_file(dialog, make_shared_template(tmp_path), monkeypatch)
    dialog.panel.select_all.click()
    qt = Mock()
    qt.platformName.return_value = "offscreen"
    qt.clipboard.return_value.text.return_value = dialog.panel.start.text()
    monkeypatch.setattr(clipboard, "QApplication", qt)
    dialog.panel.copy_end.click()
    assert dialog.status.text() == tr("capture.copy_failed")


def test_multiline_input_keeps_feedback_visible(dialog: CaptureDialog) -> None:
    positions = dialog.positions
    initial_height = positions.height()
    positions.edit.setPlainText("1,2,3,4\n5,6,7,8\n9,10,11,12")
    wait_until(lambda: positions.height() > initial_height)
    assert positions.edit.geometry().bottom() < positions.summary.geometry().top()
    assert positions.summary.geometry().bottom() < positions.height()
    assert positions.edit.verticalScrollBar().maximum() == 0
    positions.clear.click()
    wait_until(lambda: positions.height() == initial_height)


def test_file_positions_are_explicit_and_never_silently_clipped(
    dialog: CaptureDialog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_file(dialog, make_shared_template(tmp_path), monkeypatch)
    positions = dialog.positions
    point = "https://wplace.live/?lat=0&lng=0"
    positions.edit.setPlainText(point)
    positions.apply.click()
    assert dialog.canvas.selection() is None
    assert dialog.recenter.isVisible()
    positions.edit.setPlainText(f"\n{point}\n\n  (Tl X: 1023, Tl Y: 1023, Px X: 995, Px Y: 995)\n(1024, 1024, 2, 1)")
    assert dialog.canvas.selection() is None
    QTest.keyClick(positions.edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert dialog.canvas.selection() == (6, 1, 8, 7)
    assert dialog.panel.start.text() == "(1023, 1023, 995, 995)"
    assert dialog.panel.end.text() == "(1024, 1024, 2, 1)"
    dialog.panel.width_box.setValue(5)
    assert dialog.canvas.selection() == (6, 1, 5, 7)
    positions.apply.click()
    assert dialog.canvas.selection() == (6, 1, 8, 7)
    positions.edit.setPlainText(f"{point}\n\n1565, 2947")
    assert not positions.apply.isEnabled()
    assert positions.summary.text() == tr("capture.invalid_line", line=3)
    positions.clear.click()
    assert dialog.canvas.selection() == (6, 1, 8, 7)
    positions.edit.setPlainText("1,2,3,4")
    positions.apply.click()
    assert dialog.status.text() == tr("capture.outside")
    assert dialog.canvas.selection() == (6, 1, 8, 7)
    positions.edit.setPlainText(f"{point}\n1023,1023,980,990")
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_: False))
    positions.apply.click()
    assert dialog.canvas.selection() == (6, 1, 8, 7)
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_: True))
    positions.apply.click()
    assert dialog.canvas.selection() == (0, 0, 12, 7)


def test_map_crop_reuses_pixels_and_preserves_selection_on_expansion_and_failure(
    dialog: CaptureDialog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tile = QImage(1000, 1000, QImage.Format.Format_ARGB32)
    tile.fill(Qt.GlobalColor.transparent)
    tile.setPixelColor(2, 5, QColor(Qt.GlobalColor.red))
    source = tmp_path / "tile.png"
    assert tile.save(str(source))
    data = source.read_bytes()
    calls: list[set[tuple[int, int]]] = []

    async def download(keys: Iterable[tuple[int, int]]) -> dict[tuple[int, int], bytes]:
        calls.append(set(keys))
        if len(calls) > 2:
            raise OSError("offline")
        return dict.fromkeys(calls[-1], data)

    monkeypatch.setattr(capture, "download_tiles", download)
    positions = dialog.positions
    positions.edit.setPlainText("0,0,0,0\n2047,2047,999,999")
    positions.apply.click()
    assert not calls
    positions.edit.setPlainText("2,2,1,5\n2,2,3,5")
    positions.apply.click()
    wait_until(lambda: dialog.export.isEnabled())
    assert calls == [{(2, 2)}]
    assert dialog.canvas.selection() == (1, 5, 3, 1)
    dialog.expand.click()
    wait_until(lambda: dialog.export.isEnabled())
    assert len(calls[1]) == 8
    assert (2, 2) not in calls[1]
    assert dialog.canvas.selection() == (1001, 1005, 3, 1)
    positions.edit.setPlainText("2,2,2,5")
    positions.apply.click()
    assert dialog.canvas.selection() is None
    assert dialog.recenter.isVisible()
    positions.edit.setPlainText("2,2,3,5\n2,2,1,5")
    positions.apply.click()
    assert len(calls) == 2
    dialog.refresh.click()
    wait_until(lambda: dialog.export.isEnabled())
    assert dialog.status.text() == tr("capture.load_failed")
    assert dialog.canvas.selection() == (1001, 1005, 3, 1)
    target = tmp_path / "output.png"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(target), ""))
    dialog.export.click()
    wait_until(lambda: dialog.export.isEnabled())
    image = QImage(str(target))
    assert (image.width(), image.height()) == (3, 1)
    assert [image.pixelColor(x, 0).alpha() for x in range(3)] == [0, 255, 0]
    assert image.pixelColor(1, 0) == QColor(Qt.GlobalColor.red)
    positions.edit.setPlainText("2,2,1,5\n2,2,1,5")
    positions.apply.click()
    assert dialog.canvas.selection() == (1001, 1005, 1, 1)
    dialog.yesButton.click()
    wait_until(lambda: dialog.yesButton.isEnabled())
    assert dialog.status.text() == tr("capture.transparent")
    assert dialog.take_source() is None
    dialog.export.click()
    wait_until(lambda: dialog.export.isEnabled())
    assert QImage(str(target)).pixelColor(0, 0).alpha() == 0
    assert len(calls) == 3


@pytest.mark.parametrize("use_template", [False, True])
def test_escape_waits_for_export(
    dialog: CaptureDialog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_template: bool
) -> None:
    _open_file(dialog, make_shared_template(tmp_path), monkeypatch)
    dialog.panel.select_all.click()
    target = tmp_path / "output.png"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(target), ""))
    started, resume = Event(), Event()
    write = Export.write

    def hold_write(request: Export) -> LocalizedText | None:
        started.set()
        assert resume.wait(5)
        return write(request)

    monkeypatch.setattr(Export, "write", hold_write)
    try:
        (dialog.yesButton if use_template else dialog.export).click()
        wait_until(started.is_set)
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        assert dialog.isVisible()
        assert not dialog.cancelButton.isEnabled()
    finally:
        resume.set()

    if use_template:
        wait_until(lambda: not dialog.isVisible())
        assert dialog.result() == int(dialog.DialogCode.Accepted)
        source = dialog.take_source()
        assert source is not None
        target = Path(source)
    else:
        wait_until(lambda: dialog.cancelButton.isEnabled() or not dialog.isVisible())
        assert dialog.isVisible()
        assert dialog.status.text() == tr("capture.saved")
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        wait_until(lambda: not dialog.isVisible())
    assert dialog.frame is not None
    assert QImage(str(target)).size() == dialog.frame.image.size()


def test_close_cancels_map_download(dialog: CaptureDialog, monkeypatch: pytest.MonkeyPatch) -> None:
    started, cancelled = Event(), Event()

    async def download(_keys: Iterable[tuple[int, int]]) -> dict[tuple[int, int], bytes]:
        try:
            started.set()
            with anyio.fail_after(5):
                await anyio.sleep_forever()
        except anyio.get_cancelled_exc_class():
            cancelled.set()
            raise
        raise AssertionError("Unexpected return")

    monkeypatch.setattr(capture, "download_tiles", download)
    dialog.positions.edit.setPlainText("0,0,0,0")
    dialog.positions.apply.click()
    wait_until(started.is_set)
    assert dialog.spinner.isVisible()
    dialog.reject()
    wait_until(cancelled.is_set)
    assert dialog.frame is None


def test_dialog_layout_focus_and_empty_clipboard_feedback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = QApplication.instance() or QApplication([])
    previous_lang = lang.get_language()
    try:
        lang.set_language("en_US")
        host = QWidget()
        host.resize(700, 500)
        host.show()
        standalone = CaptureDialog(host, None)
        standalone.show()
        app.processEvents()
        try:
            # Dialog stays within a small host window and adapts on host resize.
            assert standalone.widget.width() <= host.width()
            assert standalone.widget.height() <= host.height()
            assert isinstance(standalone.export, PrimaryPushButton)
            assert standalone.buttonLayout.indexOf(standalone.cancelButton) < standalone.buttonLayout.indexOf(
                standalone.export
            )

            host.resize(800, 600)
            app.processEvents()
            assert standalone.widget.width() == 752
            assert standalone.widget.height() == 560

            # Multi-line status expands the footer instead of clipping vertically.
            standalone._notify(tr_lazy("config.share.unlocked"))
            wait_until(
                lambda: standalone.status.height() >= standalone.status.heightForWidth(standalone.status.width())
            )

            # Empty clipboard append reports feedback instead of failing silently.
            qt = Mock()
            qt.clipboard.return_value.text.return_value = ""
            monkeypatch.setattr(positions, "QApplication", qt)
            standalone.positions.append.click()
            assert standalone.status.text() == tr("capture.clipboard_empty")

            # Applying positions focuses the canvas so arrow keys nudge immediately.
            _open_file(standalone, make_shared_template(tmp_path), monkeypatch)
            standalone.positions.edit.setPlainText("(1023, 1023, 995, 995)\n(1024, 1024, 2, 1)")
            standalone.positions.edit.setFocus()
            wait_until(standalone.positions.edit.hasFocus)
            standalone.positions.apply.click()
            assert standalone.canvas.selection() == (6, 1, 8, 7)
            focused = QApplication.focusWidget()
            assert focused is standalone.canvas
            QTest.keyClick(focused, Qt.Key.Key_Right)
            assert standalone.canvas.selection() == (7, 1, 8, 7)
        finally:
            standalone.reject()
            assert QThreadPool.globalInstance().waitForDone(5000)
            standalone.deleteLater()
            host.close()
            host.deleteLater()
            app.processEvents()
    finally:
        lang.set_language(previous_lang)


def test_source_tabs_switch_keep_active_frame_and_retranslate(
    dialog: CaptureDialog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous_lang = lang.get_language()
    try:
        assert dialog.source.currentRouteKey() == "map"
        assert dialog.expand.isVisible()
        assert dialog.refresh.isVisible()
        assert not dialog.browse.isVisible()

        _open_file(dialog, make_shared_template(tmp_path), monkeypatch)
        dialog.panel.select_all.click()
        loaded = dialog.frame
        assert loaded is not None
        assert dialog.source.currentRouteKey() == "file"
        assert dialog.browse.isVisible()
        assert not dialog.expand.isVisible()

        # Re-clicking the active tab keeps the loaded frame and selection.
        dialog.source.widget("file").click()
        assert dialog.frame is loaded
        assert dialog.canvas.selection() is not None

        # Retranslating updates tab labels without resetting mode or frame.
        target_lang = "en_US" if previous_lang != "en_US" else "zh_CN"
        lang.set_language(target_lang)
        dialog.retranslate()
        assert dialog.source.widget("map").text() == tr("capture.map")
        assert dialog.source.widget("file").text() == tr("capture.file")
        assert dialog.source.currentRouteKey() == "file"
        assert dialog.frame is loaded

        # Switching tabs resets the frame and restores map actions.
        dialog.source.widget("map").click()
        assert dialog.source.currentRouteKey() == "map"
        assert dialog.frame is None
        assert dialog.canvas.selection() is None
        assert dialog.expand.isVisible()
        assert not dialog.browse.isVisible()
    finally:
        lang.set_language(previous_lang)
