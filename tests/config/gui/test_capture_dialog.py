from collections.abc import Iterable, Iterator
from pathlib import Path
from threading import Event

import anyio
import pytest
from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QWidget

from app.gui.capture import CaptureDialog
from app.gui.widgets import ConfirmDialog
from app.i18n import tr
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
    box.source.setCurrentIndex(1)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
    box.browse.click()
    wait_until(lambda: box.frame is not None)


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
    dialog.reject()
    wait_until(cancelled.is_set)
    assert dialog.frame is None
