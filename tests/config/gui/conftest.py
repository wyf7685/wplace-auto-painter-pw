import os
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if os.name == "nt":
    os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ["WINDIR"]) / "Fonts"))

import pytest
from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QApplication

import app.gui.config.template.preview as template_preview_module
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.sections import Section
from tests.config.gui.helpers import wait_for_editor


@pytest.fixture
def config_editor(
    monkeypatch: pytest.MonkeyPatch, _isolated_config: None
) -> Iterator[tuple[QApplication, ConfigEditorWidget]]:
    monkeypatch.setattr(template_preview_module, "_PREVIEW_DEBOUNCE_MS", 0)
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    editor = ConfigEditorWidget()
    wait_for_editor(editor)
    editor.select_user(editor.session.add_user().key)
    editor.session.accept_saved_users(editor.session.snapshot((Section.USERS,)))
    editor.resize(960, 650)
    editor.show()
    app.processEvents()
    try:
        yield app, editor
    finally:
        editor.shutdown()
        editor.user_detail_card.preview.set_source(None, None)
        assert QThreadPool.globalInstance().waitForDone(5000)
        editor.close()
        editor.deleteLater()
        app.processEvents()
