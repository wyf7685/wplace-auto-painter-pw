import json
import os
import threading
from pathlib import Path
from uuid import UUID

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog
from qfluentwidgets import LineEdit

from app import const
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.forms.adapters import SourceAdapter
from app.i18n import Lang, tr
from tests.config.gui.helpers import (
    fill_valid_user,
    make_test_image,
    reload_users,
    save_users,
    wait_preview_image,
    wait_until,
)


def test_browse_template_source_fills_only_empty_alias(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, editor = config_editor
    path = tmp_path / "chosen.png"
    make_test_image(path)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args, **_kwargs: (str(path), ""))
    form = editor.user_detail_card
    adapter = form.adapters[("_template_source",)]
    assert isinstance(adapter, SourceAdapter)
    source = adapter.control
    assert isinstance(source, LineEdit)
    assert source.isReadOnly()
    QTest.keyClicks(source, "manual.png")
    assert not source.text()
    adapter.action_button.click()
    assert form.value(("_template_source",)) == str(path)
    assert ("template", "file_id") not in form.adapters
    assert not editor.session.users[0].fields[("template", "file_id")]
    assert form.value(("template", "alias")) == path.stem
    assert editor.session.users[0].fields[("template", "alias")] == path.stem
    replacement = tmp_path / "replacement.png"
    make_test_image(replacement)
    form.set_value(("_template_source",), str(replacement))
    assert form.value(("template", "alias")) == path.stem
    form.set_value(("template", "alias"), "  ")
    form.set_value(("_template_source",), str(path))
    assert editor.session.users[0].fields[("template", "alias")] == path.stem


def test_template_preview_tracks_crop_alias_saved_image_and_user(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, isolated_lang: Lang
) -> None:
    app, editor = config_editor
    form = editor.user_detail_card
    preview = form.preview
    source = fill_valid_user(editor, tmp_path)
    form.set_value(("template", "alias"), "Red tile")
    form.set_value(("selected_area",), "16,18,12,10")
    form.scroll_area.ensureWidgetVisible(preview.toggle)
    app.processEvents()
    assert preview.image.isVisible()

    image = wait_preview_image(preview)
    assert image.width() == image.height() * 2
    assert image.pixelColor(0, 0).name() == "#ff0000"
    form.scroll_area.ensureWidgetVisible(preview.image)
    app.processEvents()
    assert image.height() <= preview.image.height() <= 200
    rendered = editor.grab().toImage()
    center = preview.image.mapTo(editor, preview.image.rect().center())
    assert rendered.pixelColor(center * rendered.devicePixelRatio()).name() == "#ff0000"
    assert save_users(editor).success
    source.unlink()
    saved = json.loads(const.USERS_CONFIG_FILE.read_text(encoding="utf-8"))["users"][0]["template"]
    assert UUID(saved["file_id"]).version == 4
    assert saved["alias"] == "Red tile"
    reload_users(editor)
    first = editor.session.users[0].key
    editor.select_user(first)
    assert not editor.has_unsaved_changes()
    assert form.value(("template", "alias")) == "Red tile"
    assert wait_preview_image(preview).pixelColor(0, 0).name() == "#ff0000"
    replacement = tmp_path / "blue.png"
    blue = QImage(20, 800, QImage.Format.Format_ARGB32)
    blue.fill(Qt.GlobalColor.blue)
    assert blue.save(str(replacement))
    adapter = form.adapters[("_template_source",)]
    assert isinstance(adapter, SourceAdapter)
    clear = adapter.clear_button
    assert not clear.isEnabled()
    form.set_value(("_template_source",), str(replacement))
    assert wait_preview_image(preview).pixelColor(0, 0).name() == "#0000ff"
    QTest.mouseClick(clear, Qt.MouseButton.LeftButton)
    assert not clear.isEnabled()
    assert not editor.has_unsaved_changes()
    assert wait_preview_image(preview).pixelColor(0, 0).name() == "#ff0000"
    form.set_value(("_template_source",), str(replacement))
    form.set_value(("selected_area",), "")
    assert form.value(("template", "alias")) == "Red tile"
    assert wait_preview_image(preview).pixelColor(0, 0).name() == "#0000ff"
    assert preview.image.height() <= 200
    form.set_value(("selected_area",), "20,0,1,1")
    wait_until(lambda: preview.image.text() == tr("config.template_preview.outside"))
    isolated_lang.set_language("en_US" if isolated_lang.get_language() != "en_US" else "zh_CN")
    preview.retranslate()
    assert preview.image.text() == tr("config.template_preview.outside")
    editor.select_user(editor.session.add_user().key)
    assert not form.value(("template", "alias"))
    assert preview.image.text() == tr("config.template_preview.empty")
    QTest.mouseClick(preview.toggle, Qt.MouseButton.LeftButton)
    assert not preview.image.isVisible()


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_preview_rejects_nonregular_files(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _, editor = config_editor
    path = tmp_path / "invalid.png"
    if kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO unavailable")
        os.mkfifo(path)
    else:
        path.mkdir()
    reads = []
    read = Path.read_bytes

    def guarded_read(candidate: Path) -> bytes:
        if candidate == path:
            reads.append(candidate)
            return b""
        return read(candidate)

    monkeypatch.setattr(Path, "read_bytes", guarded_read)
    preview = editor.user_detail_card.preview
    preview.set_source(path, None)
    wait_until(lambda: preview.image.text() == tr("config.template.read_failed"))
    assert not reads


def test_preview_coalesces_pending_images(
    config_editor: tuple[QApplication, ConfigEditorWidget], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, editor = config_editor
    preview = editor.user_detail_card.preview
    paths = [tmp_path / f"{index}.png" for index in range(3)]
    for path in paths:
        make_test_image(path)
    entered, release = threading.Event(), threading.Event()
    reads = []
    read = Path.read_bytes

    def held_read(path: Path) -> bytes:
        if path in paths:
            reads.append(path)
            if path == paths[0]:
                entered.set()
                assert release.wait(5)
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", held_read)
    try:
        for index, path in enumerate(paths):
            preview.set_source(path, None if index == 0 else (0, 0, 10, 5))
            # Deliver each debounce timeout while the first read is still blocked.
            preview._timer.stop()
            preview._timer.timeout.emit()
            if index == 0:
                assert entered.wait(5)
    finally:
        release.set()
    image = wait_preview_image(preview)
    assert image.width() == image.height() * 2
    assert reads == [paths[0], paths[-1]]
