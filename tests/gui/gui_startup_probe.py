import sys
from pathlib import Path
from typing import override

import pytest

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

    from app import __main__ as entry

    patch = pytest.MonkeyPatch()
    if "--frozen" in sys.argv:
        sys.argv.remove("--frozen")
        # Exercise frozen argument handling while using the source tree's assets.
        patch.setattr(entry, "IS_FROZEN", True)

    if "--version" in sys.argv or ("--no-gui" in sys.argv and not entry.IS_FROZEN):
        if "--no-gui" in sys.argv:

            async def offline_painter() -> bool:
                from app.i18n import lang

                (root / "check").write_text(lang.get_language(), encoding="utf-8")
                return True

            patch.setattr(entry, "run_painter", offline_painter)
        entry.main()
        assert "PySide6" not in sys.modules
        assert "app.gui" not in sys.modules
        return

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QSystemTrayIcon, QWidget

    from app.gui import application
    from app.gui.update import UpdateState
    from app.gui.update.controller import GuiUpdateController
    from app.gui.widgets import show_info_dialog
    from app.i18n import tr_lazy

    def show_message(parent: QWidget | None, title: str, content: str) -> None:
        def dismiss() -> None:
            dialog = QApplication.activeModalWidget()
            if dialog is not None and dialog.isVisible():
                (root / "dialog").write_text(content, encoding="utf-8")
                dialog.close()

        QTimer.singleShot(0, dismiss)
        show_info_dialog(parent, title, content)

    patch.setattr(application, "show_info_dialog", show_message)

    class ProbeUpdater(GuiUpdateController):
        def __init__(self) -> None:
            super().__init__()
            self._state = UpdateState.IDLE

        @override
        def check(self, *, notify_errors: bool) -> None:
            (root / "check").write_text(str(notify_errors), encoding="utf-8")
            QApplication.quit()

        @override
        def fetch_installed_release_notes(self, version: str) -> None:
            self.installed_notes_failed.emit(version, tr_lazy("update.error.network_failed"))

    patch.setattr(application, "GuiUpdateController", ProbeUpdater)
    patch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: False))
    patch.setattr(ProbeUpdater, "cleanup_old_helpers", staticmethod(lambda: None))
    sys.argv.extend(["--update-ready-file", str(root / "update" / "ready")])
    entry.main()


if __name__ == "__main__":
    main()
