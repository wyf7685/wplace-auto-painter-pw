import base64
import json
from pathlib import Path

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QFileDialog
from qfluentwidgets import InfoBar

from app.config import load_shared_template
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.forms.adapters import SourceAdapter
from app.i18n import tr
from tests.config.gui.helpers import fill_valid_user, save_users, wait_preview_image


def _share(tmp_path: Path, **options: object) -> Path:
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


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, "#aaaaaa"),
        ({"colorPaletteMode": "all"}, "#aaaaaa"),
        ({"colorPaletteMode": "free"}, "#d2d2d2"),
        ({"colorPaletteMode": "template", "templateColorIdxs": [0, 1, 1, 64]}, "#000000"),
        ({"colorPaletteMode": "template", "templateColorIdxs": [0, -1, 64]}, "#aaaaaa"),
        ({"colorPaletteMode": "template"}, "#aaaaaa"),
        ({"colorPaletteMode": "unlocked", "templateColorIdxs": [1]}, "#aaaaaa"),
    ],
)
def test_share_palette(tmp_path: Path, options: dict[str, object], expected: str) -> None:
    result = load_shared_template(_share(tmp_path, **options))
    assert result.coords.as_tuple() == (1023, 1023, 989, 994)
    assert result.unlocked == (options.get("colorPaletteMode") == "unlocked")
    image = QImage.fromData(result.png)
    assert (image.width(), image.height()) == (28, 17)
    assert image.pixelColor(27, 16).name() == expected


def test_unlocked_share_preview_and_save(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app, editor = config_editor
    fill_valid_user(editor, tmp_path)
    form = editor.user_detail_card
    form.set_value(("selected_area",), "0,0,5,5")
    path = _share(tmp_path, colorPaletteMode="unlocked")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args: (str(path), ""))
    source = form.adapters[("_template_source",)]
    assert isinstance(source, SourceAdapter)
    source.action_button.click()
    app.processEvents()
    assert source.line_edit.text() == str(path)
    assert not form.value(("selected_area",))
    assert any(
        bar.isVisible() and bar.content == tr("config.share.unlocked") for bar in editor.window().findChildren(InfoBar)
    )
    assert wait_preview_image(form.preview).pixelColor(0, 0).name() == "#aaaaaa"
    path.unlink()
    assert save_users(editor).success
    saved = json.loads(editor.users_file.read_text(encoding="utf-8"))["users"][0]
    assert saved.get("selected_area") is None
    template = saved["template"]
    assert template["alias"] == "overlay.png"
    assert template["coords"] == {"tlx": 1023, "tly": 1023, "pxx": 989, "pxy": 994}
    stored = QImage(str(editor.templates_dir / f"{template['file_id']}.png"))
    assert stored.pixelColor(27, 16).name() == "#aaaaaa"


def test_invalid_share_preserves_draft(
    config_editor: tuple[QApplication, ConfigEditorWidget], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, editor = config_editor
    fill_valid_user(editor, tmp_path)
    before = editor.session.users[0].fields.copy()
    path = _share(tmp_path, canvas={"type": "headquarters"})
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args: (str(path), ""))
    source = editor.user_detail_card.adapters[("_template_source",)]
    assert isinstance(source, SourceAdapter)
    source.action_button.click()
    assert editor.session.users[0].fields == before
