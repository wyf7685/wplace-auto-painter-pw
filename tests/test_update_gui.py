import os
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import app.gui.config.editor as editor_module
import app.gui.update_controller as update_module
from app.gui.about_page import AboutPage
from app.gui.auto_update import AutoUpdateScheduler
from app.gui.controller import Controller
from app.gui.logging import LogBridge
from app.gui.main_window import MainWindow
from app.gui.runtime import TaskRuntime
from app.gui.update_controller import GuiUpdateController, UpdateState
from app.i18n import lang, tr
from app.update.model import (
    MigrationPendingError,
    PackageManifest,
    PreparedUpdate,
    ReleaseAssetSpec,
    UpdateInfo,
    UpdateManifest,
    UpdatePathError,
)
from app.update.service import UpdateService


def test_update_card_state_and_action() -> None:
    app = QApplication.instance() or QApplication([])
    invoked: list[bool] = []
    page = AboutPage(QIcon(), lambda: invoked.append(True))
    assert page.update_progress_bar.isHidden()
    assert page.release_notes_card.isHidden()

    page.set_update_state("available", "1.2.3", "## Highlights\n\n- Faster updates")
    assert "1.2.3" in page.update_card.button.text()
    assert page.update_card.button.isEnabled()
    assert not page.release_notes_card.isHidden()
    assert "1.2.3" in page.release_notes_title.text()
    assert "Highlights" in page.release_notes_browser.toPlainText()
    assert "Faster updates" in page.release_notes_browser.toPlainText()

    page.update_card.clicked.emit()
    assert invoked == [True]

    page.set_update_state("downloading", "1.2.3", "## Highlights\n\n- Faster updates")
    assert not page.update_progress_bar.isHidden()
    assert page.update_progress_bar.value() == 0
    page.set_update_progress(50, 100)
    assert "50%" in page.update_card.contentLabel.text()
    assert page.update_progress_bar.value() == 50
    assert not page.update_card.button.isEnabled()

    page.set_update_state("ready", "1.2.3", "## Highlights\n\n- Faster updates")
    assert page.update_progress_bar.isHidden()
    assert not page.release_notes_card.isHidden()

    page.set_update_state("current")
    assert page.release_notes_card.isHidden()

    page.deleteLater()
    app.processEvents()


# qfluentwidgets/components/navigation/navigation_widget.py:366 `.contains(e.pos())`
# DeprecationWarning: Function: 'QMouseEvent.pos() const' is marked as deprecated
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_about_page_initializes_with_latest_update_state() -> None:
    app = QApplication.instance() or QApplication([])
    window = MainWindow(
        QIcon(),
        latest_log_sequence=lambda: 0,
        on_start=lambda: None,
        on_stop=lambda: None,
        on_save=lambda: None,
        on_update=lambda: None,
        on_exit=lambda: None,
    )
    try:
        window.set_update_state("downloading", "1.2.3", "## Changes", "2.0.0")
        window.set_update_progress(25, 100)
        window.show_main_window()
        app.processEvents()
        navigation_item = window.navigationInterface.widget("AboutPage")
        assert navigation_item is not None
        QTest.mouseClick(navigation_item.itemWidget, Qt.MouseButton.LeftButton)
        app.processEvents()
        page = window._about_content
        assert page is not None
        assert page.isVisible()
        assert page.update_progress_bar.value() == 25
        assert "25%" in page.update_card.contentLabel.text()
        assert "1.2.3" in page.update_card.contentLabel.text()
        assert "2.0.0" in page.update_card.contentLabel.text()

        window.set_update_state("ready", "1.2.3", "## Changes")
        window.set_update_progress(99, 100)
        assert "2.0.0" not in page.update_card.contentLabel.text()
        assert page.update_progress_bar.isHidden()
        assert "Changes" in page.release_notes_browser.toPlainText()
    finally:
        window.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("language", ["zh_CN", "en_US"])
def test_intermediate_update_keeps_target_notes_and_latest(language: str) -> None:
    app = QApplication.instance() or QApplication([])
    previous = lang.get_language()
    lang.set_language(language)
    page = AboutPage(QIcon(), lambda: None)
    try:
        states: tuple[UpdateState, ...] = ("available", "downloading", "ready", "applying")
        for state in states:
            page.set_update_state(state, "0.3.0", "Bridge notes", "0.4.0")
            if state == "downloading":
                page.set_update_progress(1, 0)
                assert "0%" in page.update_card.contentLabel.text()
                page.set_update_progress(101, 100)
                assert "100%" in page.update_card.contentLabel.text()
            content = page.update_card.contentLabel.text()
            assert "0.3.0" in content
            assert "0.4.0" in content
            assert ("最新版" if language == "zh_CN" else "latest") in content
            assert "0.4.0" not in page.update_card.button.text()
            assert "0.3.0" in page.release_notes_title.text()
            assert "Bridge notes" in page.release_notes_browser.toPlainText()
            assert page.update_card.button.isEnabled() == (state in {"available", "ready"})
        page.set_update_state("available", "0.4.0", "", "0.4.0")
        assert page.update_card.contentLabel.text() == tr("update.state.available", version="0.4.0")
        assert "Bridge notes" not in page.release_notes_browser.toPlainText()
    finally:
        lang.set_language(previous)
        page.deleteLater()
        app.processEvents()


def _finish_worker(updater: GuiUpdateController) -> None:
    worker = updater._thread
    assert worker is not None
    worker.join(timeout=5)
    assert not worker.is_alive()
    QApplication.processEvents()


def test_incompatible_check_localizes_only_manual_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(update_module, "IS_FROZEN", True)
    monkeypatch.setattr(UpdateService, "__init__", lambda _self: None)

    def check(_service: UpdateService) -> None:
        raise UpdatePathError("internal path detail")

    monkeypatch.setattr(UpdateService, "check", check)
    updater = GuiUpdateController()
    errors: list[str] = []
    updater.error_occurred.connect(errors.append)
    updater.check(notify_errors=False)
    _finish_worker(updater)
    assert updater.state == "error"
    assert not errors
    updater.check(notify_errors=True)
    _finish_worker(updater)
    assert errors == [tr("update.error.no_path")]
    app.processEvents()


@pytest.fixture
def prepared(tmp_path: Path) -> PreparedUpdate:
    asset = ReleaseAssetSpec(name="app.zip", size=1, sha256="a" * 64)
    manifest = UpdateManifest(
        schema_version=1,
        version="0.4.0",
        min_upgrade_version="0.3.0",
        compatible_releases=[],
        tag="v0.4.0",
        commit="a" * 40,
        updater_protocol=1,
        assets={"windows-x86_64": asset},
    )
    package = PackageManifest(
        schema_version=1,
        version=manifest.version,
        tag=manifest.tag,
        commit=manifest.commit,
        updater_protocol=1,
        executable="app.exe",
        managed_entries=["app.exe"],
    )
    info = UpdateInfo(manifest, asset, "", "", "Bridge notes", "0.5.0")
    return PreparedUpdate(info, tmp_path / asset.name, tmp_path / "payload", package)


def test_install_blocks_edits_and_exit_until_helper_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prepared: PreparedUpdate
) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(editor_module, "GLOBAL_CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(editor_module, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(update_module, "IS_FROZEN", True)
    monkeypatch.setattr(UpdateService, "__init__", lambda _self: None)
    monkeypatch.setattr(UpdateService, "check", lambda _self: prepared.info)
    monkeypatch.setattr(UpdateService, "prepare", lambda _self, _info, _progress: prepared)
    entered = threading.Event()
    release = threading.Event()
    gui_thread = threading.current_thread()
    attempts: list[threading.Thread] = []

    def launch(_service: UpdateService, update: PreparedUpdate) -> None:
        assert update is prepared
        attempts.append(threading.current_thread())
        if len(attempts) == 1:
            entered.set()
            assert release.wait(timeout=5)
            raise MigrationPendingError("internal migration detail")

    monkeypatch.setattr(UpdateService, "launch_helper", launch)
    updater = GuiUpdateController()
    exits: list[tuple[str, threading.Thread]] = []
    errors: list[str] = []
    controller = Controller(
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=AutoUpdateScheduler(updater),
        tray_available=False,
        on_exit=lambda source: exits.append((source, threading.current_thread())),
    )
    updater.error_occurred.connect(errors.append)
    window = controller.window
    editor = window.config_editor
    try:
        editor.finish_pending_save()
        window.switchTo(window.about_page)
        page = window._about_content
        assert page is not None
        for attempt in range(2):
            controller.handle_update_action()
            _finish_worker(updater)
            assert "0.4.0" in page.update_card.button.text()
            assert "0.5.0" in page.update_card.contentLabel.text()
            controller.handle_update_action()
            _finish_worker(updater)
            assert updater.state == "ready"
            controller.handle_update_action()
            assert not editor.isEnabled()
            assert not page.update_card.button.isEnabled()
            if attempt == 0:
                assert entered.wait(timeout=5)
                controller.actions.exit("tray")
                updater.install()
                updater.download()
                updater.check(notify_errors=True)
                assert not exits
                assert len(attempts) == 1
                release.set()
                _finish_worker(updater)
                assert errors == [tr("update.error.migration_pending")]
                assert not exits
                assert editor.isEnabled()
                assert page.update_card.button.isEnabled()
        _finish_worker(updater)
        assert len(attempts) == 2
        assert gui_thread not in attempts
        assert exits == [("update_restart", gui_thread)]
    finally:
        release.set()
        controller.close()
        app.processEvents()
