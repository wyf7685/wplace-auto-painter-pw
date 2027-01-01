import os
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if os.name == "nt":
    os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ["WINDIR"]) / "Fonts"))

import pytest
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from app.gui.shell import MainWindow
from app.gui.state import MainWindowState


@pytest.fixture
def update_window(_isolated_config: None) -> Iterator[tuple[QApplication, MainWindow]]:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    window = MainWindow(
        QIcon(),
        window_state=MainWindowState(),
        latest_log_sequence=lambda: 0,
        on_start=lambda: None,
        on_stop=lambda: None,
        on_save=lambda: None,
        on_update=lambda: None,
        on_exit=lambda: None,
        on_show_release_notes=lambda _installed: None,
    )
    try:
        yield app, window
    finally:
        window.config_editor.shutdown()
        window.allow_exit()
        window.close()
        window.deleteLater()
        app.processEvents()
