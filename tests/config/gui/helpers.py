import base64
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.persistence import SaveResult
from app.gui.config.sections import Section
from app.gui.config.template import TemplatePreview

if TYPE_CHECKING:
    from concurrent.futures import Executor

    from app.gui.album.persistence import AlbumFiles, AlbumPreferences


def make_shared_template(tmp_path: Path, **options: object) -> Path:
    image = QImage(1, 1, QImage.Format.Format_ARGB32)
    image.fill(0xFFAAAAAA)
    source = tmp_path / "paid.png"
    assert image.save(str(source))
    payload = {
        "schemaVersion": "1",
        "id": "example",
        "name": "overlay.png",
        "bounds": {
            "north": 0.001,
            "south": -0.002,
            "west": -0.002,
            "east": 0.003,
        },
        "image": {
            "dataUrl": "data:image/png;base64," + base64.b64encode(source.read_bytes()).decode(),
            "width": 1,
            "height": 1,
        },
        **options,
    }
    path = tmp_path / "template.wplace"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def make_test_image(path: Path) -> None:
    image = QImage(20, 20, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.red)
    assert image.save(str(path))


def fill_valid_user(editor: ConfigEditorWidget, tmp_path: Path) -> Path:
    path = tmp_path / "source.png"
    make_test_image(path)
    form = editor.user_detail_card
    form.set_value(("credentials", "token"), "redacted-test-token")
    form.set_value(("template", "coords"), "1,2,3,4")
    form.set_value(("_template_source",), str(path))
    return path


def save_users(editor: ConfigEditorWidget, *, show_message: bool = False) -> SaveResult:
    results: list[SaveResult] = []
    loop = QEventLoop()
    timer = QTimer(loop)
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)

    def completed(result: SaveResult) -> None:
        results.append(result)
        loop.quit()

    editor.request_save(completed, show_message=show_message, scope=Section.USERS)
    timer.start(10000)
    if not results:
        loop.exec()
    timer.stop()
    assert results, "Configuration save did not finish"
    return results[0]


def wait_until(ready: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5.0
    tick = QTimer()
    tick.setInterval(10)
    tick.start()
    try:
        while not ready():
            if time.monotonic() >= deadline:
                pytest.fail(f"Timed out waiting for {ready}")
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.WaitForMoreEvents)
    finally:
        tick.stop()


def read_saved_preferences(files: AlbumFiles, executor: Executor | None) -> AlbumPreferences:
    # Queue the read behind pending writes: polling gui.json can block atomic replacement on Windows.
    assert executor is not None
    saved = executor.submit(files.load_preferences)
    wait_until(saved.done)
    return saved.result()


def reload_users(editor: ConfigEditorWidget) -> None:
    editor.reload_users_button.click()
    wait_until(lambda: not editor.is_busy)


def wait_preview_image(preview: TemplatePreview) -> QImage:
    def _ready() -> bool:
        pixmap = preview.image.pixmap()
        return pixmap is not None and not pixmap.isNull()

    deadline = time.monotonic() + 5.0
    tick = QTimer()
    tick.setInterval(10)
    tick.start()
    try:
        while not _ready():
            if time.monotonic() >= deadline:
                pytest.fail(preview.image.text())
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.WaitForMoreEvents)
    finally:
        tick.stop()
    return preview.image.pixmap().toImage()
