import os
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if os.name == "nt":
    os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ["WINDIR"]) / "Fonts"))

import pytest
from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QApplication

import app.gui.config.template_preview as template_preview_module
from app.config import UsersConfig
from app.gui.config.editor import ConfigEditorWidget


@pytest.fixture
def config_editor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[QApplication, ConfigEditorWidget]]:
    monkeypatch.setattr(UsersConfig, "_cache", None)
    monkeypatch.setattr(template_preview_module, "_PREVIEW_DEBOUNCE_MS", 0)
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    editor = ConfigEditorWidget(
        global_file=tmp_path / "global.json", users_file=tmp_path / "users.json", templates_dir=tmp_path / "templates"
    )
    editor.finish_pending_operations()
    editor.add_user_btn.click()
    editor.session.accept_saved_users(editor.session.snapshot())
    editor.resize(960, 650)
    editor.show()
    app.processEvents()
    try:
        yield app, editor
    finally:
        editor.finish_pending_operations()
        editor.user_detail_card.preview.set_source(None, None)
        assert QThreadPool.globalInstance().waitForDone(5000)
        editor.close()
        editor.deleteLater()
        app.processEvents()
