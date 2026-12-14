import sys
from pathlib import Path
from time import perf_counter
from typing import override

import pytest
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from app import const


def main() -> None:
    root = Path(sys.argv.pop())
    const.DATA_DIR = root / "data"
    const.LOGS_DIR = root / "logs"
    const.UPDATES_DIR = const.DATA_DIR / "updates"
    const.TEMPLATES_DIR = const.DATA_DIR / "templates"
    const.USER_CONTEXT_DIR = const.DATA_DIR / "user_context"
    const.GLOBAL_CONFIG_FILE = const.DATA_DIR / "global.json"
    const.USERS_CONFIG_FILE = const.DATA_DIR / "users.json"
    const.GLOBAL_SCHEMA_FILE = const.DATA_DIR / ".global.schema.json"
    const.USERS_SCHEMA_FILE = const.DATA_DIR / ".users.schema.json"
    const.ensure_runtime_directories()

    from app.gui import application, run_gui
    from app.gui.update import GuiUpdateController

    class ProbeUpdater(GuiUpdateController):
        def __init__(self) -> None:
            super().__init__()
            self._state = "idle"

        @override
        def check(self, *, notify_errors: bool) -> None:
            (root / "check").write_text(str(notify_errors), encoding="utf-8")
            QApplication.quit()

        @override
        def fetch_installed_release_notes(self, version: str) -> None:
            self.installed_notes_failed.emit(version, "Offline startup probe")

    patch = pytest.MonkeyPatch()
    patch.setattr(application, "GuiUpdateController", ProbeUpdater)
    patch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: False))
    patch.setattr(ProbeUpdater, "cleanup_old_helpers", staticmethod(lambda *_args, **_kwargs: None))
    run_gui(root / "update" / "ready", [("entry", perf_counter())])


if __name__ == "__main__":
    main()
