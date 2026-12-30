import os
import time
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

import app.config.model as config_module
import app.gui.config.editor.widget as editor_module
import app.gui.update.controller as update_module
import app.gui.update.coordinator as controller_module
from app.config import GlobalConfig, UsersConfig
from app.gui.controller import Controller
from app.gui.logging import LogBridge
from app.gui.release_notes.dialog import ReleaseNotesDialog
from app.gui.runtime import TaskRuntime
from app.gui.state import CachedReleaseNotes, GUIState
from app.gui.update.controller import GuiUpdateController
from app.gui.update.model import DownloadProgress, UpdateSnapshot, UpdateState
from app.gui.update.network import Metadata
from app.gui.update.scheduler import AutoUpdateScheduler
from app.i18n import lang, tr
from app.update import UpdateErrorCode
from app.update.model import ReleaseAssetSpec, UpdateInfo, UpdateManifest
from app.version import BuildInfo


def _wait_dialog_finished(dialog: ReleaseNotesDialog) -> None:
    loop = QEventLoop()
    timer = QTimer(loop)
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    done = False

    def mark_done(*_args: object) -> None:
        nonlocal done
        done = True
        loop.quit()

    dialog.finished.connect(mark_done)
    dialog.accept()
    timer.start(2000)
    if not done:
        loop.exec()
    timer.stop()
    assert done, "Dialog did not finish before timeout"
    QApplication.processEvents()


def _patch_controller_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    version: str,
    check_update: bool,
    empty_users_cache: bool = True,
) -> None:
    monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig.model_construct(check_update=check_update))
    monkeypatch.setattr(UsersConfig, "_cache", UsersConfig.model_construct(users=[]) if empty_users_cache else None)
    for mod in (config_module, editor_module):
        monkeypatch.setattr(mod, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
        monkeypatch.setattr(mod, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    monkeypatch.setattr(controller_module, "get_app_version", lambda: version)


def test_proactive_notification_tray_deferral_and_first_boot_popup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    _patch_controller_env(monkeypatch, tmp_path, version="0.2.6", check_update=False)
    state = GUIState()

    updater = GuiUpdateController()
    updater._state = UpdateState.IDLE
    tray_messages: list[str] = []
    exits: list[str] = []
    controller = Controller(
        gui_state=state,
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=AutoUpdateScheduler(updater),
        tray_available=True,
        on_exit=exits.append,
    )
    monkeypatch.setattr(controller.tray, "show", lambda: None)
    monkeypatch.setattr(controller.tray, "showMessage", lambda _title, text, *_args: tray_messages.append(text))
    try:
        controller.start()
        controller.window.config_editor.finish_pending_operations()
        app.processEvents()

        # Hidden-to-tray update discovery defers the in-window InfoBar until restored (MAA GrowlHelper pattern).
        controller.window.hide()
        app.processEvents()
        asset = ReleaseAssetSpec(name="app.zip", size=1, sha256="a" * 64)
        manifest = UpdateManifest(
            schema_version=1,
            version="0.3.0",
            min_upgrade_version="0.2.0",
            compatible_releases=[],
            tag="v0.3.0",
            commit="b" * 40,
            updater_protocol=1,
            assets={"windows-x86_64": asset},
        )
        updater._info = UpdateInfo(
            manifest,
            asset,
            "",
            "https://example.com/releases/v0.3.0",
            "## 升级说明\n\n- 请先升级到 v0.3.0 完成配置拆分。",
            "0.4.0",
        )
        updater._set_state(UpdateState.AVAILABLE)
        app.processEvents()

        assert controller.window.has_update_badge
        assert len(tray_messages) == 1
        assert "0.3.0" in tray_messages[0]
        assert controller.updates.notifications.banner is None

        controller.window.show_main_window()
        app.processEvents()
        assert controller.updates.notifications.banner is not None
        assert "0.3.0" in controller.updates.notifications.banner.titleLabel.text()
        assert "请先升级到 v0.3.0" in controller.updates.notifications.banner.contentLabel.text()

        # Clicking the notification's action button closes the banner and opens the dialog.
        assert controller.updates.notifications.view_button is not None
        controller.updates.notifications.view_button.click()
        app.processEvents()
        assert controller.updates.notifications.banner is None
        dialog = controller.window.release_notes.current
        assert dialog is not None
        assert "0.3.0" in dialog.title_label.text()
        dialog.do_not_remind_checkbox.setChecked(True)
        assert not controller.window.has_update_badge
        assert state.dismissed_update_version == "0.3.0"
        dialog.do_not_remind_checkbox.setChecked(False)
        assert state.dismissed_update_version is None
        assert controller.window.has_update_badge
        dialog.do_not_remind_checkbox.setChecked(True)
        dialog.close()
        app.processEvents()

        # Dismissed version stays quiet (both banner and About badge).
        controller.updates.notifications._notified_version = None
        updater._set_state(UpdateState.AVAILABLE)
        app.processEvents()
        assert controller.updates.notifications.banner is None
        assert not controller.window.has_update_badge

        # Simulating update restart marks pending_first_boot for the target version.
        controller.accept_exit("update_restart")
        assert exits == ["update_restart"]
        assert state.cached_release_notes is not None
        assert state.cached_release_notes.pending_first_boot
    finally:
        controller.close()
        app.processEvents()

    # Next boot on updated v0.3.0 automatically pops the post-update release notes once and enables review on AboutPage.
    monkeypatch.setattr(controller_module, "get_app_version", lambda: "0.3.0")
    updater2 = GuiUpdateController()
    updater2._state = UpdateState.IDLE
    controller2 = Controller(
        gui_state=state,
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater2,
        scheduler=AutoUpdateScheduler(updater2),
        tray_available=False,
        on_exit=lambda _src: None,
    )
    try:
        controller2.start()
        controller2.window.hide()
        controller2.window.config_editor.finish_pending_operations()
        app.processEvents()
        assert state.cached_release_notes.pending_first_boot
        assert controller2.window.release_notes.current is None
        controller2.window.show_main_window()
        app.processEvents()
        first_boot_dialog = controller2.window.release_notes.current
        assert first_boot_dialog is not None
        assert first_boot_dialog._installed_mode
        assert "0.3.0" in first_boot_dialog.title_label.text()
        assert not state.cached_release_notes.pending_first_boot
        first_boot_dialog.close()
        app.processEvents()

        controller2.window.switchTo(controller2.window.about_page)
        about = controller2.window._about_content
        assert about is not None
        assert not about.current_release_notes_button.isHidden()
    finally:
        controller2.close()
        app.processEvents()


@pytest.mark.parametrize("action", ["startup", "close", "hide", "download", "notification", "minimize", "modal"])
def test_source_mode_fetches_current_version_notes_on_startup_and_about_button(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, action: str
) -> None:
    app = QApplication.instance() or QApplication([])
    _patch_controller_env(monkeypatch, tmp_path, version="0.3.0", check_update=True)
    monkeypatch.setattr(update_module, "IS_FROZEN", False)
    fetched: list[str] = []
    monkeypatch.setattr(Metadata, "start", lambda _job, url: fetched.append(url))
    state = GUIState()

    updater = GuiUpdateController()
    assert updater.state is UpdateState.UNSUPPORTED
    scheduler = AutoUpdateScheduler(updater)
    controller = Controller(
        gui_state=state,
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=scheduler,
        tray_available=False,
        on_exit=lambda _src: None,
        fetch_installed_notes_on_startup=True,
    )
    try:
        controller.start()
        controller.window.config_editor.finish_pending_operations()
        # A source-mode check would reset the simulated available update to unsupported.
        scheduler.stop()
        notes_job = updater._notes
        assert notes_job is not None
        window = controller.window
        if action == "close":
            controller.updates.show_release_notes(installed=True)
            loading = window.release_notes.current
            assert loading is not None
            loading.close()
        elif action == "hide":
            window.hide()
        elif action in {"download", "notification", "minimize", "modal"}:
            asset = ReleaseAssetSpec(name="app.zip", size=1, sha256="a" * 64)
            manifest = UpdateManifest(
                schema_version=1,
                version="0.3.1",
                min_upgrade_version="0.2.0",
                compatible_releases=[],
                tag="v0.3.1",
                commit="b" * 40,
                updater_protocol=1,
                assets={"windows-x86_64": asset},
            )
            updater._info = UpdateInfo(manifest, asset, "", "", "New release", "0.3.1")
            if action == "minimize":
                # The offscreen backend has no HWND for the frameless window's placement query.
                if os.name == "nt" and os.environ.get("QT_QPA_PLATFORM") == "offscreen":
                    monkeypatch.setattr("qframelesswindow.windows.win_utils.isMaximized", lambda _handle: False)
                window.showMinimized()
            elif action == "modal":
                controller.updates.show_release_notes(installed=True)
            updater._set_state(UpdateState.AVAILABLE)
            if action in {"minimize", "modal"}:
                assert controller.updates.notifications.banner is None
            else:
                assert controller.updates.notifications.banner is not None
            if action == "download":
                controller.updates.show_release_notes()
                updater._set_state(UpdateState.DOWNLOADING)
                updater.progress_changed.emit(DownloadProgress(42, 100, 856))
        notes_job._finish(("## Changes\n\n- Split `data/config.json`", "https://example.com/releases/tag/v0.3.0"))
        app.processEvents()

        assert len(fetched) == 1
        assert fetched[0].endswith("/releases/tags/v0.3.0")
        assert state.installed_release_notes is not None
        dialog = window.release_notes.current
        if action == "hide":
            assert not window.isVisible()
            assert dialog is None
            window.show_main_window()
            app.processEvents()
            restored = window.release_notes.current
            assert restored is not None
            assert restored.is_installed_mode
            assert "data/config.json" in restored.notes_browser.toPlainText()
            return
        if action == "close":
            assert dialog is None or dialog.is_closing
            return
        if action == "download":
            assert dialog is not None
            assert not dialog.is_installed_mode
            assert dialog.progress_bar.value() == 42
            assert dialog.download_details.speed_label.text() == "856 B/s"
            return
        if action == "minimize":
            assert dialog is None
            assert controller.updates.notifications.banner is None
            window.showNormal()
            app.processEvents()
            banner = controller.updates.notifications.banner
            assert banner is not None
            assert window.release_notes.current is None
            banner.close()
            app.processEvents()
            restored = window.release_notes.current
            assert restored is not None
            assert restored.is_installed_mode
            assert state.last_seen_version == "0.3.0"
            return
        assert state.last_seen_version == "0.3.0"
        assert dialog is not None
        assert dialog._installed_mode
        assert "data/config.json" in dialog.notes_browser.toPlainText()
        if action in {"notification", "modal"}:
            banner = controller.updates.notifications.banner
            assert banner is None
            _wait_dialog_finished(dialog)
            deadline = time.monotonic() + 3.0
            tick = QTimer()
            tick.setInterval(10)
            tick.start()
            try:
                while time.monotonic() < deadline:
                    banner = controller.updates.notifications.banner
                    if banner is not None and banner.isVisible():
                        break
                    QApplication.processEvents(QEventLoop.ProcessEventsFlag.WaitForMoreEvents)
            finally:
                tick.stop()
            assert controller.updates.notifications.banner is not None
            assert controller.updates.notifications.banner.isVisible()
            if action == "notification":
                controller.updates.show_release_notes(installed=True)
                reopened_notes = window.release_notes.current
                assert reopened_notes is not None
                _wait_dialog_finished(reopened_notes)
                assert controller.updates.notifications.banner is None
            return
        dialog.close()
        app.processEvents()

        controller.window.switchTo(controller.window.about_page)
        about = controller.window._about_content
        assert about is not None
        opened: list[str] = []
        monkeypatch.setattr(controller_module, "open_safe_https_url", opened.append)
        assert about.update_card.button.text() == tr("update.action.open_releases")
        about.update_card.button.click()
        assert opened == [controller_module.REPOSITORY_RELEASES_URL]
        assert not about.current_release_notes_button.isHidden()
        about.current_release_notes_button.click()
        app.processEvents()
        reopened = controller.window.release_notes.current
        assert reopened is not None
        assert len(fetched) == 1
        assert "data/config.json" in reopened.notes_browser.toPlainText()
    finally:
        controller.close()
        app.processEvents()


@pytest.mark.parametrize("bridge_withdrawn", [False, True])
def test_refresh_waits_for_notes_and_replaces_only_the_latest_notification(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bridge_withdrawn: bool
) -> None:
    app = QApplication.instance() or QApplication([])
    _patch_controller_env(monkeypatch, tmp_path, version="0.3.6", check_update=False)
    monkeypatch.setattr(update_module, "IS_FROZEN", True)
    requests: list[Metadata[UpdateInfo | bool | None]] = []
    monkeypatch.setattr(Metadata, "start", lambda job, _url: requests.append(job))
    updater = GuiUpdateController()
    updater._local = BuildInfo("0.3.6", "v0.3.6", None, 2)
    state = GUIState()
    controller = Controller(
        gui_state=state,
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=AutoUpdateScheduler(updater),
        tray_available=False,
        on_exit=lambda _src: None,
    )
    asset = ReleaseAssetSpec(name="app.zip", size=1, sha256="a" * 64)

    def candidate(version: str) -> UpdateInfo:
        manifest = UpdateManifest(
            schema_version=1,
            version=version,
            min_upgrade_version="0.2.0",
            compatible_releases=[],
            tag=f"v{version}",
            commit="b" * 40,
            updater_protocol=1,
            assets={"windows-x86_64": asset},
        )
        return UpdateInfo(manifest, asset, "", "", f"Notes {version}", version)

    try:
        controller.start()
        controller.window.config_editor.finish_pending_operations()
        app.processEvents()
        updater._info = candidate("0.3.7")
        updater._set_state(UpdateState.AVAILABLE)
        updater.check(notify_errors=False)
        controller.updates.show_release_notes()
        dialog = controller.window.release_notes.current
        assert dialog is not None
        updater.check(notify_errors=False)
        updater.check(notify_errors=False)
        assert len(requests) == 1
        requests[0].completed.emit(candidate("0.3.8"))
        assert "0.3.7" in dialog.title_label.text()
        assert updater.snapshot.version == "0.3.7"
        _wait_dialog_finished(dialog)
        assert len(requests) == 2
        requests[1]._finish(candidate("0.3.8"))
        notifications = controller.updates.notifications
        banner = notifications.banner
        assert banner is not None
        assert "0.3.8" in banner.titleLabel.text()
        updater.check(notify_errors=False)
        requests[-1]._finish(replace(candidate("0.3.8"), latest_version="0.4.0"))
        assert notifications.banner is banner
        controller.window.resize(controller.window.width() + 10, controller.window.height())
        assert "0.4.0" in banner.titleLabel.text()
        updater.check(notify_errors=False)
        requests[-1]._finish(candidate("0.4.1"))
        assert notifications.banner is not None
        assert notifications.banner is not banner
        assert "0.4.1" in notifications.banner.titleLabel.text()
        assert state.cached_release_notes is not None
        assert state.cached_release_notes.release_notes == "Notes 0.4.1"
        controller.window.hide()
        for version in ("0.4.2", "0.4.3"):
            updater.check(notify_errors=False)
            requests[-1]._finish(candidate(version))
        controller.window.show_main_window()
        app.processEvents()
        assert notifications.banner is not None
        assert "0.4.3" in notifications.banner.titleLabel.text()
        updater.check(notify_errors=False)
        if bridge_withdrawn:
            requests[-1]._finish(replace(candidate("0.4.3"), latest_version="0.5.0"))
            banner = notifications.banner
            cached = state.cached_release_notes
            updater.check(notify_errors=False)
            requests[-1]._fail(UpdateErrorCode.HTTP_STATUS.error(status=404))
            requests[-1]._fail(UpdateErrorCode.HTTP_STATUS.error(status=503))
            assert notifications.banner is banner
            assert controller.window.has_update_badge
            assert state.cached_release_notes is cached
            updater.check(notify_errors=False)
            requests[-1]._fail(UpdateErrorCode.INVALID_MANIFEST.error())
        else:
            requests[-1]._finish(None)
        assert notifications.banner is not None
        assert controller.window.has_update_badge
        assert state.cached_release_notes is not None
        requests[-1]._finish(False)
        assert notifications.banner is None
        assert not controller.window.has_update_badge
        assert state.cached_release_notes is None
    finally:
        controller.close()
        updater.close()
        app.processEvents()


def test_dialog_reuse_update_callback_and_manual_fetch_error_or_dismiss(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    _patch_controller_env(monkeypatch, tmp_path, version="0.3.1", check_update=False)

    monkeypatch.setattr(Metadata, "start", lambda _job, _url: None)
    updater = GuiUpdateController()
    updater._state = UpdateState.IDLE
    downloads: list[bool] = []
    monkeypatch.setattr(updater, "download", lambda: downloads.append(True))

    controller = Controller(
        gui_state=GUIState(),
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=AutoUpdateScheduler(updater),
        tray_available=False,
        on_exit=lambda _src: None,
    )
    try:
        controller.start()
        controller.window.config_editor.finish_pending_operations()
        app.processEvents()

        # 1) Failed manual fetch replaces loading state in open dialog.
        controller.updates.show_release_notes(installed=True)
        dialog = controller.window.release_notes.current
        assert dialog is not None
        assert updater._notes is not None
        updater._notes._fail(RuntimeError("network offline"))
        app.processEvents()
        failed = tr("update.release_notes.load_failed", detail=tr("update.error.unexpected"))
        assert dialog.notes_browser.toPlainText() == failed
        assert "network offline" not in failed

        previous = lang.get_language()
        try:
            updater.fetch_installed_release_notes("0.3.1")
            assert updater._notes is not None
            updater._notes._fail(UpdateErrorCode.MIGRATION_PENDING.error())
            lang.set_language("en_US" if previous != "en_US" else "zh_CN")
            dialog.retranslate()
            assert dialog.notes_browser.toPlainText() == tr(
                "update.release_notes.load_failed", detail=tr("update.error.migration_pending")
            )
        finally:
            lang.set_language(previous)

        # 2) Reusing open installed-notes dialog for an available update enables update action.
        updater._state = UpdateState.AVAILABLE
        dialog = controller.window.show_release_notes_dialog(
            UpdateSnapshot(UpdateState.AVAILABLE, "0.4.0", "## Upgrade")
        )
        assert dialog.yesButton.isEnabled()
        dialog.yesButton.click()
        assert downloads == [True]
        dialog.close()
        app.processEvents()

        # 3) Closing manual loading dialog before slow fetch completes does not reopen it.
        controller.updates.show_release_notes(installed=True)
        closing_dialog = controller.window.release_notes.current
        assert closing_dialog is not None
        closing_dialog.close()
        app.processEvents()
        assert updater._notes is not None
        updater._notes._finish(("## Notes\n\n- Fixed", "https://example.com/releases/tag/v0.3.1"))
        app.processEvents()
        assert controller.window.release_notes.current is None or controller.window.release_notes.current.is_closing
    finally:
        controller.close()
        app.processEvents()


def test_available_update_viewed_in_open_dialog_is_not_announced_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    _patch_controller_env(monkeypatch, tmp_path, version="0.3.1", check_update=False)
    updater = GuiUpdateController()
    controller = Controller(
        gui_state=GUIState(),
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=AutoUpdateScheduler(updater),
        tray_available=False,
        on_exit=lambda _: None,
    )
    try:
        controller.start()
        controller.window.config_editor.finish_pending_operations()
        app.processEvents()
        snapshot = UpdateSnapshot(UpdateState.AVAILABLE, "0.4.0", "Upgrade")
        dialog = controller.window.show_release_notes_dialog(snapshot)
        updater.state_changed.emit(snapshot)
        _wait_dialog_finished(dialog)
        assert controller.window.can_show_notification
        assert controller.updates.notifications.banner is None
        updater.state_changed.emit(snapshot)
        assert controller.updates.notifications.banner is None
        updater.state_changed.emit(UpdateSnapshot(UpdateState.AVAILABLE, "0.4.1", "New release"))
        assert controller.updates.notifications.banner is not None
    finally:
        controller.close()
        app.processEvents()


def test_failed_dialog_open_keeps_first_boot_pending(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    _patch_controller_env(monkeypatch, tmp_path, version="1.0.0", check_update=False, empty_users_cache=False)
    state = GUIState(
        cached_release_notes=CachedReleaseNotes(version="1.0.0", release_notes="Notes", pending_first_boot=True)
    )
    updater = GuiUpdateController()
    saved: list[str | None] = []
    controller = Controller(
        gui_state=state,
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=AutoUpdateScheduler(updater),
        tray_available=False,
        on_exit=lambda _: None,
        on_persist_state=lambda: saved.append(state.last_seen_version),
    )

    def fail(_snapshot: UpdateSnapshot, **_kwargs: object) -> None:
        raise RuntimeError("dialog failed")

    try:
        controller.start()
        with monkeypatch.context() as patch:
            patch.setattr(controller.window, "show_release_notes_dialog", fail)
            with pytest.raises(RuntimeError, match="dialog failed"):
                controller.updates.show_release_notes(installed=True)
        assert state.cached_release_notes is not None
        assert state.cached_release_notes.pending_first_boot
        assert state.last_seen_version is None
        controller.updates.show_release_notes(installed=True)
        app.processEvents()
        assert saved.count("1.0.0") == 1
        assert not state.cached_release_notes.pending_first_boot
    finally:
        controller.close()
        app.processEvents()


def test_update_error_notification_localizes_and_retranslates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    _patch_controller_env(monkeypatch, tmp_path, version="0.3.1", check_update=False)
    updater = GuiUpdateController()
    controller = Controller(
        gui_state=GUIState(),
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=AutoUpdateScheduler(updater),
        tray_available=False,
        on_exit=lambda _src: None,
    )
    previous = lang.get_language()
    try:
        controller.start()
        controller.window.config_editor.finish_pending_operations()
        app.processEvents()
        lang.set_language("zh_CN")
        updater.error_occurred.emit(update_module._error_detail(UpdateErrorCode.NETWORK_FAILED.error()))
        previous_bar = controller.updates.notifications._error_bar
        assert previous_bar is not None
        closed: list[bool] = []
        previous_bar.closedSignal.connect(lambda: closed.append(True))
        updater.error_occurred.emit(update_module._error_detail(UpdateErrorCode.HTTP_STATUS.error(status=503)))
        assert closed == [True]
        app.processEvents()
        bar = controller.updates.notifications._error_bar
        assert bar is not None
        assert bar.titleLabel.text() == tr("update.error.title")
        assert bar.contentLabel.text() == tr("update.error.content", detail=tr("update.error.http_status", status=503))
        controller._sync_language("en_US")
        assert lang.get_language() == "en_US"
        assert bar.titleLabel.text() == tr("update.error.title")
        assert bar.contentLabel.text() == tr("update.error.content", detail=tr("update.error.http_status", status=503))
    finally:
        lang.set_language(previous)
        controller.close()
        app.processEvents()
