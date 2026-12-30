import json
import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import override

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, Qt, QTimer
from PySide6.QtGui import QFont, QIcon, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import InfoBar, Theme, qconfig, setTheme

import app.config.model as config_module
import app.gui.config.editor.widget as editor_module
from app.config import GlobalConfig, ThemeMode, UsersConfig
from app.gui.album.persistence import AlbumFiles
from app.gui.capture import CaptureDialog
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.forms.adapters import SourceAdapter
from app.gui.config.persistence import SaveResult
from app.gui.config.sections import Section
from app.gui.config.template import ShareDialog
from app.gui.controller import Controller
from app.gui.logging import LogBridge, LogEntry
from app.gui.runtime import RunMode, RunRequest, RuntimeState, TaskRuntime
from app.gui.shell import ToolRowWidget
from app.gui.shell.main_window import NavigationPage
from app.gui.state import GUIState
from app.gui.theme import apply_configured_theme
from app.gui.update import UpdateState
from app.gui.update.controller import GuiUpdateController
from app.gui.update.scheduler import AutoUpdateScheduler
from app.gui.widgets import ConfirmDialog, UnsavedChangesDialog
from app.i18n import lang, tr
from app.log import logger
from app.wplace.album import AlbumConfig
from app.wplace.album.progress import AlbumProgress, AlbumStatus, RunPhase, UserRunSnapshot
from tests.config.gui.helpers import read_saved_preferences, reload_users, wait_until
from tests.config.persistence.helpers import make_png, make_session, save_all


class LocalUpdater(GuiUpdateController):
    def __init__(self) -> None:
        super().__init__()
        self._state = UpdateState.IDLE
        self.checks: list[bool] = []

    @override
    def check(self, *, notify_errors: bool) -> None:
        self.checks.append(notify_errors)

    @override
    def install(self) -> None:
        self._set_state(UpdateState.APPLYING)
        self.restart_requested.emit()


@pytest.fixture
def app() -> QApplication:
    instance = QApplication.instance() or QApplication([])
    assert isinstance(instance, QApplication)
    return instance


@pytest.fixture
def exits() -> list[str]:
    return []


@pytest.fixture
def updater() -> LocalUpdater:
    return LocalUpdater()


@pytest.fixture
def controller(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exits: list[str], updater: LocalUpdater
) -> Iterator[Controller]:
    monkeypatch.setattr(GlobalConfig, "_cache", None)
    monkeypatch.setattr(UsersConfig, "_cache", None)
    for module in (config_module, editor_module):
        monkeypatch.setattr(module, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(config_module, "USERS_SCHEMA_FILE", tmp_path / ".users.schema.json")
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(config_module, "GLOBAL_SCHEMA_FILE", tmp_path / ".config.schema.json")
    monkeypatch.setattr(editor_module, "GLOBAL_CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    controller = Controller(
        gui_state=GUIState(),
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=AutoUpdateScheduler(updater, initial_delay_ms=0),
        tray_available=True,
        on_exit=exits.append,
    )
    monkeypatch.setattr(controller.tray, "show", lambda: None)
    monkeypatch.setattr(controller.runtime, "start", lambda _request: pytest.fail("Unexpected painter start"))
    previous_theme = qconfig.themeMode.value
    previous_language = lang.get_language()
    try:
        controller.start()
        controller.window.config_editor.finish_pending_operations()
        wait_until(lambda: not controller.configuration.is_busy)
        controller.window.config_editor.add_user_btn.click()
        app.processEvents()
        yield controller
    finally:
        controller.close()
        lang.set_language(previous_language)
        setTheme(previous_theme)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def _save_result(editor: ConfigEditorWidget, trigger: Callable[[], None]) -> SaveResult:
    results: list[SaveResult] = []
    loop = QEventLoop()
    timer = QTimer(loop)
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)

    def completed(result: SaveResult) -> None:
        results.append(result)
        loop.quit()

    editor.save_finished.connect(completed)
    try:
        trigger()
        if not results:
            timer.start(5000)
            loop.exec()
        assert results, "No save result"
        (result,) = results
        return result
    finally:
        timer.stop()
        editor.save_finished.disconnect(completed)


def _dialog() -> UnsavedChangesDialog:
    dialog = QApplication.activeModalWidget()
    assert isinstance(dialog, UnsavedChangesDialog)
    return dialog


def _configure(editor: ConfigEditorWidget, tmp_path: Path) -> None:
    image = QImage(2, 2, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.red)
    source = tmp_path / "source.png"
    assert image.save(str(source))
    editor.user_detail_card.set_value(("credentials", "token"), "test-token")
    editor.user_detail_card.set_value(("template", "coords"), "0,0,0,0")
    editor.user_detail_card.set_value(("_template_source",), str(source))


@pytest.mark.parametrize("terminal", [RuntimeState.STOPPED, RuntimeState.ERROR])
def test_cancel_reload_after_runtime_ends_restores_actions(controller: Controller, terminal: RuntimeState) -> None:
    editor = controller.window.config_editor
    editor.select_globals()
    controller.runtime.state_changed.emit(RuntimeState.RUNNING)
    editor.global_form.set_value(("check_update",), False)

    def stop_and_cancel() -> None:
        dialog = QApplication.activeModalWidget()
        assert isinstance(dialog, ConfirmDialog)
        controller.runtime.state_changed.emit(terminal)
        dialog.no_button.click()

    QTimer.singleShot(0, stop_and_cancel)
    editor.reload_global_button.click()
    assert not editor.is_busy
    assert editor.global_form.value(("check_update",)) is False
    assert editor.session.has_global_changes()
    assert editor.status_label.text() == tr("config.status.modified")
    assert editor.save_global_button.isEnabled()
    assert editor.reload_global_button.isEnabled()
    assert editor.save_users_button.isEnabled()
    assert editor.reload_users_button.isEnabled()


def test_reload_confirmation_blocks_tray_actions(controller: Controller, exits: list[str]) -> None:
    editor = controller.window.config_editor
    editor.global_form.set_value(("check_update",), False)
    results: list[SaveResult] = []

    def interrupt() -> None:
        dialog = QApplication.activeModalWidget()
        assert isinstance(dialog, ConfirmDialog)
        controller.actions.start()
        controller.actions.exit("tray")
        editor.request_save(results.append, show_message=False)
        dialog.no_button.click()

    QTimer.singleShot(0, interrupt)
    editor.reload_from_disk(Section.GLOBAL)
    assert not editor.is_busy
    assert not exits
    assert [result.error for result in results] == [tr("config.save.busy")]
    assert editor.session.has_global_changes()


def test_capture_without_accounts_keeps_current_page_and_blocks_tray(
    controller: Controller, exits: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    window = controller.window
    editor = window.config_editor
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
    editor.remove_user_btn.click()
    assert not editor.session.users
    window.goto_logs_page()
    wait_until(lambda: window._navigation_items[NavigationPage.LOGS].isSelected)
    blocked: list[bool] = []
    monkeypatch.setattr(controller, "show_busy", lambda: blocked.append(True))
    execute = CaptureDialog.exec

    def exec_with_interrupt(dialog: CaptureDialog) -> int:
        def interrupt() -> None:
            controller.actions.start()
            controller.actions.exit("tray")
            controller.actions.save()
            dialog.reject()

        QTimer.singleShot(0, interrupt)
        return execute(dialog)

    monkeypatch.setattr(CaptureDialog, "exec", exec_with_interrupt)
    QTest.mouseClick(window._capture_item.itemWidget, Qt.MouseButton.LeftButton)
    assert blocked == [True, True, True]
    assert not exits
    assert not editor.is_busy
    assert not editor.session.users
    assert window.stackedWidget.currentWidget() is window.logs_page
    assert window._navigation_items[NavigationPage.LOGS].isSelected


def test_share_import_blocks_tray_actions(
    controller: Controller, exits: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    first = editor.session.users[0]
    editor.add_user_btn.click()
    editor.select_user(first.key)
    path = tmp_path / "broken.wplace"
    path.write_text("{}", encoding="utf-8")
    results: list[SaveResult] = []
    blocked: list[bool] = []
    monkeypatch.setattr(controller, "show_busy", lambda: blocked.append(True))

    def interrupt() -> None:
        controller.actions.start()
        controller.actions.exit("tray")
        controller.actions.save()
        editor.reload_from_disk(Section.USERS)
        editor.request_save(results.append, show_message=False)

    execute = ShareDialog.exec

    def exec_with_interrupt(dialog: ShareDialog) -> int:
        QTimer.singleShot(0, interrupt)
        return execute(dialog)

    monkeypatch.setattr(ShareDialog, "exec", exec_with_interrupt)
    editor.user_detail_card._import_template(path)
    assert blocked == [True, True, True]
    assert [result.error for result in results] == [tr("config.save.busy")]
    assert not exits
    assert not editor.is_busy
    assert editor.session.selected_key == first.key


@pytest.fixture
def active_album(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.gui import configuration_coordinator
    from app.gui.shell import main_window
    from app.wplace.album import model

    now = datetime.now(UTC)
    monkeypatch.setattr(model, "START", now - timedelta(days=1))
    monkeypatch.setattr(model, "END", now + timedelta(days=6))
    monkeypatch.setattr(main_window, "END", model.END)
    monkeypatch.setattr(main_window, "START", model.START)
    monkeypatch.setattr(main_window, "is_album_active", lambda: True)
    monkeypatch.setattr(configuration_coordinator, "is_album_active", lambda: True)


@pytest.fixture
def saved_album(active_album: None, tmp_path: Path) -> None:
    del active_album
    files = AlbumFiles(tmp_path)
    files.save_mode(RunMode.COMBINED)
    files.save(AlbumConfig(users=["user-1"], min_energy=38))


def _progress(energy: int, user_id: int = 7) -> AlbumProgress:
    return AlbumProgress(
        user_id=user_id,
        energy=energy,
        capacity=115,
        gold=20,
        packs=0,
        placed=1,
        copies=0,
        mice=0,
        clicks=10,
        bar=1,
        upgrades=("cell",),
        recharge_seconds=60,
        observed_at=datetime(2026, 12, 26, 12, tzinfo=UTC),
    )


def _read_history(controller: Controller) -> dict[str, AlbumProgress]:
    coordinator = controller.configuration
    assert coordinator._executor is not None
    return coordinator._executor.submit(coordinator.files.load_snapshots).result(timeout=5)


@pytest.fixture
def cached_account(active_album: None, tmp_path: Path) -> None:
    del active_album
    source = tmp_path / "seed.png"
    source.write_bytes(make_png())
    session = make_session(file_id="", source=source, identifier="first")
    assert save_all(session, tmp_path / "users.json", tmp_path / "templates").success
    AlbumFiles(tmp_path).save_snapshots({"first": _progress(31)})


@pytest.mark.usefixtures("cached_account")
def test_cached_album_survives_startup_paint_and_committed_identity_changes(
    controller: Controller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = controller.window
    page = window.album_editor
    editor = window.config_editor
    assert page is not None
    rows = page.progress_view.rows
    assert rows["user-1"].energy_label.text() == "31 / 115"
    assert rows["user-2"].energy_label.text() == tr("album.page.value.none")

    _configure(editor, tmp_path)
    assert _save_result(editor, editor.save_users_button.click).success
    controller.runtime.state_changed.emit(RuntimeState.RUNNING)
    controller.runtime.progress.emit(UserRunSnapshot(identifier="first", phase=RunPhase.PAINTING))
    assert rows["user-1"].energy_label.text() == "31 / 115"
    controller.runtime.state_changed.emit(RuntimeState.STOPPED)

    editor.select_user("user-1")
    editor.user_detail_card.set_value(("identifier",), "renamed")
    assert rows["user-1"].energy_label.text() == "31 / 115"
    assert _read_history(controller) == {"first": _progress(31)}
    assert _save_result(editor, editor.save_users_button.click).success
    assert _read_history(controller) == {"renamed": _progress(31)}
    editor.reload_users_button.click()
    wait_until(lambda: not controller.configuration.is_busy)
    assert page.progress_view.rows["user-1"].energy_label.text() == "31 / 115"

    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_args, **_kwargs: True)
    editor.select_user("user-1")
    editor.remove_user_btn.click()
    editor.user_detail_card.set_value(("identifier",), "renamed")
    assert _save_result(editor, editor.save_users_button.click).success
    assert _read_history(controller) == {}
    assert page.progress_view.rows["user-2"].energy_label.text() == tr("album.page.value.none")


def _append_user_copy(path: Path, identifier: str) -> None:
    document = json.loads(path.read_bytes())
    document["users"].append({**document["users"][0], "identifier": identifier})
    path.write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.usefixtures("cached_account")
def test_repairing_duplicate_identifiers_does_not_assign_ambiguous_history(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = controller.window.config_editor
    page = controller.window.album_editor
    assert page is not None
    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_args, **_kwargs: True)
    _append_user_copy(editor.users_file, "first")
    reload_users(editor)
    assert editor.persisted_accounts() == {"user-1": "first", "user-2": "first"}
    assert all(row.energy_label.text() == tr("album.page.value.none") for row in page.progress_view.rows.values())
    editor.select_user("user-2")
    editor.user_detail_card.set_value(("identifier",), "second")
    assert _save_result(editor, editor.save_users_button.click).success
    assert _read_history(controller) == {}
    reload_users(editor)
    assert editor.persisted_accounts() == {"user-1": "first", "user-2": "second"}
    assert all(row.energy_label.text() == tr("album.page.value.none") for row in page.progress_view.rows.values())


@pytest.fixture
def cached_pair(cached_account: None, tmp_path: Path) -> None:
    del cached_account
    _append_user_copy(tmp_path / "users.json", "second")
    AlbumFiles(tmp_path).save_snapshots({"first": _progress(31), "second": _progress(42, 8)})


@pytest.mark.usefixtures("cached_pair")
def test_users_reload_prunes_only_removed_accounts_before_identifier_reuse(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = controller.window.config_editor
    page = controller.window.album_editor
    assert page is not None
    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_args, **_kwargs: True)
    original = editor.users_file.read_bytes()
    editor.users_file.write_bytes(b"{")
    reload_users(editor)
    assert _read_history(controller) == {"first": _progress(31), "second": _progress(42, 8)}
    document = json.loads(original)
    del document["users"][0]
    editor.users_file.write_text(json.dumps(document), encoding="utf-8")
    reload_users(editor)
    assert _read_history(controller) == {"second": _progress(42, 8)}
    assert page.progress_view.rows["user-1"].energy_label.text() == "42 / 115"
    editor.users_file.write_bytes(original)
    reload_users(editor)
    assert page.progress_view.rows["user-1"].energy_label.text() == tr("album.page.value.none")
    assert page.progress_view.rows["user-2"].energy_label.text() == "42 / 115"


@pytest.fixture
def invalid_recharge(cached_pair: None, tmp_path: Path) -> None:
    del cached_pair
    path = AlbumFiles(tmp_path).snapshots
    document = json.loads(path.read_bytes())
    document["users"]["first"]["recharge_seconds"] = 1e306
    path.write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.usefixtures("invalid_recharge")
def test_startup_skips_overflowing_interval_and_keeps_valid_history(controller: Controller, tmp_path: Path) -> None:
    page = controller.window.album_editor
    assert page is not None
    assert page.progress_view.rows["user-1"].energy_label.text() == tr("album.page.value.none")
    assert page.progress_view.rows["user-2"].energy_label.text() == "42 / 115"
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    assert _save_result(editor, editor.save_users_button.click).success
    assert _read_history(controller) == {"second": _progress(42, 8)}


@pytest.mark.usefixtures("cached_account")
def test_only_completed_album_cycles_replace_history(controller: Controller, tmp_path: Path) -> None:
    editor = controller.window.config_editor
    page = controller.window.album_editor
    assert page is not None
    _configure(editor, tmp_path)
    editor.user_detail_card.set_value(("identifier",), "second")
    assert _save_result(editor, editor.save_users_button.click).success
    runtime = controller.runtime
    runtime.request = RunRequest(mode=RunMode.COMBINED, album=AlbumConfig())
    runtime.state_changed.emit(RuntimeState.RUNNING)
    first = UserRunSnapshot(
        identifier="first", phase=RunPhase.ALBUM, album=_progress(3), album_status=AlbumStatus.ACTIVE
    )
    runtime.progress.emit(first)
    assert page.progress_view.rows["user-1"].energy_label.text() == "3 / 115"
    runtime.progress.emit(first.model_copy(update={"phase": RunPhase.ERROR, "album_status": AlbumStatus.ERROR}))
    runtime.state_changed.emit(RuntimeState.ERROR)
    assert page.progress_view.rows["user-1"].energy_label.text() == "31 / 115"
    assert page.progress_view.rows["user-1"].task_label.text() == tr(
        "album.page.task.stale", phase=tr("album.page.phase.error")
    )
    assert _read_history(controller) == {"first": _progress(31)}

    runtime.state_changed.emit(RuntimeState.RUNNING)
    runtime.progress.emit(first.model_copy(update={"album_cycle_completed": True}))
    runtime.progress.emit(
        UserRunSnapshot(
            identifier="second",
            phase=RunPhase.ALBUM,
            album=_progress(20, 8),
            album_status=AlbumStatus.ACTIVE,
            album_cycle_completed=True,
        )
    )
    runtime.progress.emit(first.model_copy(update={"album": _progress(1), "phase": RunPhase.STOPPED}))
    runtime.state_changed.emit(RuntimeState.STOPPED)
    assert _read_history(controller) == {"first": _progress(3), "second": _progress(20, 8)}
    assert page.progress_view.rows["user-1"].energy_label.text() == "3 / 115"

    runtime.state_changed.emit(RuntimeState.RUNNING)
    runtime.progress.emit(UserRunSnapshot(identifier="first", phase=RunPhase.PAINTING, album_user_id=7))
    assert page.progress_view.rows["user-1"].energy_label.text() == "3 / 115"
    runtime.state_changed.emit(RuntimeState.STOPPED)

    runtime.state_changed.emit(RuntimeState.RUNNING)
    runtime.progress.emit(UserRunSnapshot(identifier="first", phase=RunPhase.PAINTING, album_user_id=9))
    assert page.progress_view.rows["user-1"].energy_label.text() == tr("album.page.value.none")
    assert _read_history(controller) == {"second": _progress(20, 8)}
    runtime.progress.emit(
        UserRunSnapshot(
            identifier="second", phase=RunPhase.ALBUM, album_status=AlbumStatus.ACTIVE, album=_progress(4, 8)
        )
    )
    assert page.progress_view.rows["user-2"].energy_label.text() == "4 / 115"
    runtime.progress.emit(
        UserRunSnapshot(identifier="second", phase=RunPhase.ALBUM, album_status=AlbumStatus.NOT_JOINED)
    )
    runtime.progress.emit(UserRunSnapshot(identifier="second", phase=RunPhase.ERROR, album_status=AlbumStatus.ERROR))
    assert page.progress_view.rows["user-2"].energy_label.text() == tr("album.page.value.none")
    runtime.state_changed.emit(RuntimeState.STOPPED)
    assert _read_history(controller) == {}


def test_album_cache_isolates_invalid_accounts_and_io_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = AlbumFiles(tmp_path)
    assert files.load_snapshots() == {}
    assert not files.snapshots.exists()
    files.snapshots.parent.mkdir(parents=True)
    files.snapshots.write_bytes(b"{")
    assert files.load_snapshots() == {}
    valid = _progress(42)
    files.snapshots.write_text(
        '{"users":{"valid":' + valid.model_dump_json() + ',"invalid":{"energy":10}}}', encoding="utf-8"
    )
    assert files.load_snapshots() == {"valid": valid}
    original = files.snapshots.read_bytes()

    def deny_access(*_args: object) -> None:
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", deny_access)
        files.save_snapshots({"new": _progress(1)})
    assert files.snapshots.read_bytes() == original
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", deny_access)
        assert files.load_snapshots() == {}
    files.save_snapshots({"new": _progress(1)})
    assert files.snapshots.read_bytes() == original


@pytest.mark.usefixtures("saved_album")
def test_restored_album_tracks_draft_rename_and_discard(
    controller: Controller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = controller.window
    editor = window.config_editor
    page = window.album_editor
    assert page is not None
    assert window.run_mode is RunMode.COMBINED
    assert page.config() == AlbumConfig(users=["user-1"], min_energy=38)
    _configure(editor, tmp_path)
    assert _save_result(editor, editor.save_users_button.click).success
    page.settings_panel.min_energy_edit.setText("62")
    editor.user_detail_card.set_value(("identifier",), "changed")
    assert page.config().users == ["changed"]
    monkeypatch.setattr(ConfirmDialog, "ask", lambda *_args: True)
    editor.reload_users_button.click()
    wait_until(lambda: not controller.configuration.is_busy)
    assert page.config() == AlbumConfig(users=["user-1"], min_energy=62)
    assert page.is_dirty()
    page.reload_button.click()
    wait_until(lambda: not controller.configuration.is_busy)
    assert page.config().min_energy == 38
    assert not page.is_dirty()


@pytest.mark.usefixtures("active_album")
def test_deleted_album_account_does_not_follow_identifier_typing(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = controller.window.config_editor
    page = controller.window.album_editor
    assert page is not None
    editor.user_detail_card.set_value(("identifier",), "a")
    editor.add_user_btn.click()
    editor.user_detail_card.set_value(("identifier",), "bob")
    page.load_config(AlbumConfig(users=["a"]))
    editor.select_user("user-1")
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
    editor.remove_user_btn.click()
    editor.select_user("user-2")
    control = editor.user_detail_card.adapters[("identifier",)].control
    QTest.keyClick(control, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClicks(control, "a")
    assert editor.accounts() == {"user-2": "a"}
    assert not page.progress_view.rows["user-2"].checkbox.isChecked()
    QTest.keyClicks(control, "lex")
    assert editor.accounts() == {"user-2": "alex"}
    assert not page.progress_view.rows["user-2"].checkbox.isChecked()
    assert page.progress_view.unresolved_rows[0].label.text() == tr("album.page.accounts.missing", identifier="a")
    with pytest.raises(ValueError, match="a") as error:
        page.config()
    assert str(error.value) == tr("album.page.error.missing_account", identifier="a")

    editor.user_detail_card.set_value(("identifier",), "a")
    page.progress_view.rows["user-2"].checkbox.click()
    assert not page.progress_view.unresolved_rows
    assert page.config().users == ["a"]
    editor.user_detail_card.set_value(("identifier",), "alex")
    assert page.config().users == ["alex"]


@pytest.mark.usefixtures("active_album")
def test_event_end_during_save_does_not_start_either_task(
    controller: Controller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.gui import configuration_coordinator
    from app.gui.shell import main_window

    window = controller.window
    page = window.album_editor
    assert page is not None
    _configure(window.config_editor, tmp_path)
    window.set_mode(RunMode.COMBINED)
    controller.actions.start()
    monkeypatch.setattr(configuration_coordinator, "is_album_active", lambda: False)
    monkeypatch.setattr(main_window, "is_album_active", lambda: False)
    wait_until(lambda: not controller.configuration.is_busy)
    assert window.run_mode is RunMode.PAINT
    assert page.error_label.text() == tr("album.error.inactive")
    assert all(row.mode_selector.isHidden() for row in window._tool_rows)


@pytest.mark.usefixtures("active_album")
def test_tray_and_one_shot_capture_mode_and_saved_accounts(
    controller: Controller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = controller.window
    page = window.album_editor
    assert page is not None
    files = controller.configuration.files
    assert not files.path.exists()
    assert not files.preferences.exists()
    _configure(window.config_editor, tmp_path)
    page.load_config(AlbumConfig(users=["user-1"]))
    window.config_editor.user_detail_card.set_value(("identifier",), "renamed")
    assert page.is_dirty()
    starts: list[RunRequest] = []
    monkeypatch.setattr(controller.runtime, "start", lambda request: starts.append(request) or True)
    window._tool_rows[1].mode_selector.setCurrentIndex(1)
    assert all(row.mode_selector.currentIndex() == 1 for row in window._tool_rows)
    controller.tray.start_action.trigger()
    wait_until(lambda: not controller.configuration.is_busy)
    assert starts == [RunRequest(mode=RunMode.COMBINED, album=AlbumConfig(users=["renamed"]))]
    assert files.load().users == ["renamed"]
    assert not page.is_dirty()
    page.settings_panel.min_energy_edit.setText("77")
    page.once_button.click()
    wait_until(lambda: not controller.configuration.is_busy)
    assert starts[-1] == RunRequest(mode="album_once", album=AlbumConfig(users=["renamed"], min_energy=77))
    assert starts[0].album == AlbumConfig(users=["renamed"])
    assert window.run_mode is files.load_mode() is RunMode.COMBINED
    controller.runtime.state_changed.emit(RuntimeState.STOPPING)
    assert not page.once_button.isEnabled()
    assert all(not row.mode_selector.isEnabled() for row in window._tool_rows)
    controller.runtime.state_changed.emit(RuntimeState.STOPPED)
    assert page.once_button.isEnabled()


@pytest.mark.usefixtures("active_album")
def test_broken_album_isolated_from_paint_and_reload_recovers(
    controller: Controller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = controller.window
    page = window.album_editor
    assert page is not None
    files = controller.configuration.files
    files.path.parent.mkdir(parents=True)
    files.path.write_bytes(b"{")
    page.reload_button.click()
    wait_until(lambda: not controller.configuration.is_busy)
    assert not page.save_button.isEnabled()
    assert not page.once_button.isEnabled()
    _configure(window.config_editor, tmp_path)
    starts: list[RunRequest] = []
    monkeypatch.setattr(controller.runtime, "start", lambda request: starts.append(request) or True)
    window.set_mode(RunMode.COMBINED)
    controller.actions.start()
    assert not starts
    assert not window.config_editor.users_file.exists()
    window.set_mode(RunMode.PAINT)
    controller.actions.start()
    wait_until(lambda: not controller.configuration.is_busy)
    assert starts == [RunRequest()]
    assert files.path.read_bytes() == b"{"
    files.save(AlbumConfig(min_energy=92))
    page.reload_button.click()
    wait_until(lambda: not controller.configuration.is_busy)
    assert page.config().min_energy == 92
    assert page.save_button.isEnabled()


@pytest.mark.usefixtures("active_album")
def test_album_commit_failure_blocks_start_and_keeps_only_album_dirty(
    controller: Controller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = controller.window
    page = window.album_editor
    assert page is not None
    _configure(window.config_editor, tmp_path)
    page.settings_panel.min_energy_edit.setText("78")
    files = controller.configuration.files

    def fail(_config: AlbumConfig) -> None:
        raise OSError("cannot publish")

    with monkeypatch.context() as patch:
        patch.setattr(files, "save", fail)
        window.set_mode(RunMode.ALBUM)
        controller.actions.start()
        wait_until(lambda: not controller.configuration.is_busy)
    assert page.is_dirty()
    assert not window.config_editor.has_unsaved_changes()
    assert not files.path.exists()
    assert page.error_label.text() == tr("album.error.write", path=str(files.path))
    page.save_button.click()
    wait_until(lambda: not controller.configuration.is_busy)
    assert files.load().min_energy == 78
    assert not controller.configuration.has_unsaved_changes()


@pytest.mark.usefixtures("active_album")
def test_album_guide_opens_page_switches_mode_and_persists_dismissal(controller: Controller) -> None:
    window = controller.window
    page = window.album_editor
    assert page is not None

    assert window.stackedWidget.currentWidget() is window.config_page
    assert window.has_album_guide_banner
    assert window.has_album_badge
    assert not page.mode_banner.isHidden()

    assert window._album_guide_open_btn is not None
    window._album_guide_open_btn.click()
    assert window.stackedWidget.currentWidget() is window.album_page
    assert not window.has_album_guide_banner
    assert not window.has_album_badge

    page.switch_combined_button.click()
    assert window.run_mode is RunMode.COMBINED
    assert page.mode_banner.isHidden()

    saved = read_saved_preferences(controller.configuration.files, controller.configuration._executor)
    assert saved.run_mode is RunMode.COMBINED
    assert saved.guide_dismissed is True


@pytest.mark.usefixtures("active_album")
def test_album_guide_dismiss_stays_on_config_and_persists(controller: Controller) -> None:
    window = controller.window

    assert window.has_album_guide_banner
    assert window.has_album_badge
    assert window._album_guide_dismiss_btn is not None
    window._album_guide_dismiss_btn.click()

    assert window.stackedWidget.currentWidget() is window.config_page
    assert not window.has_album_guide_banner
    assert not window.has_album_badge
    saved = read_saved_preferences(controller.configuration.files, controller.configuration._executor)
    assert saved.guide_dismissed
    assert saved.run_mode is RunMode.PAINT


@pytest.mark.usefixtures("active_album")
def test_album_only_draft_blocks_update_until_saved(
    controller: Controller, tmp_path: Path, updater: LocalUpdater, exits: list[str]
) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    assert _save_result(editor, editor.save_users_button.click).success
    page = controller.window.album_editor
    assert page is not None
    page.settings_panel.min_energy_edit.setText("89")
    updater._set_state(UpdateState.READY)
    controller.updates.handle_update_action()
    _dialog().cancel_button.click()
    assert not exits
    assert page.is_dirty()
    controller.updates.handle_update_action()
    _dialog().save_button.click()
    wait_until(lambda: not controller.configuration.is_busy)
    assert exits == ["update_restart"]
    assert controller.configuration.files.load().min_energy == 89


@pytest.mark.usefixtures("active_album")
def test_combined_failure_preserves_paint_status_and_notifies_once(controller: Controller) -> None:
    controller.runtime.request = RunRequest(mode=RunMode.COMBINED, album=AlbumConfig())
    controller.runtime.state_changed.emit(RuntimeState.RUNNING)
    failure = UserRunSnapshot(
        identifier="user-1", phase=RunPhase.ERROR, album_status=AlbumStatus.ERROR, isolated_album_failure=True
    )
    controller.runtime.progress.emit(failure)
    assert len(controller.window.findChildren(InfoBar)) == 1
    controller.runtime.progress.emit(failure.model_copy(update={"phase": "waiting"}))
    controller.runtime.progress.emit(failure.model_copy(update={"phase": "painting"}))
    controller.runtime.progress.emit(failure)
    (bar,) = controller.window.findChildren(InfoBar)
    assert bar.contentLabel.text() == tr("album.error.user", identifier="user-1")
    assert controller.window._tool_rows[0].stop_btn.isEnabled()


@pytest.mark.usefixtures("active_album")
def test_combined_auth_failure_notifies_only_for_account(controller: Controller) -> None:
    controller.runtime.request = RunRequest(mode=RunMode.COMBINED, album=AlbumConfig())
    controller.runtime.state_changed.emit(RuntimeState.RUNNING)
    controller.runtime.progress.emit(
        UserRunSnapshot(identifier="user-1", phase=RunPhase.ERROR, album_status=AlbumStatus.ERROR)
    )
    controller.runtime.user_failed.emit("user-1")
    (bar,) = controller.window.findChildren(InfoBar)
    assert bar.contentLabel.text() == tr("controller.runtime.user_failed", identifier="user-1")


def test_shutdown_drains_save_without_starting(
    controller: Controller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    starts: list[bool] = []
    monkeypatch.setattr(controller.runtime, "start", lambda _request: starts.append(True) or True)
    controller.actions.start()
    editor.shutdown()
    assert UsersConfig.load().users[0].identifier == "user-1"
    assert not starts


def test_only_saved_preferences_change_auto_checks(
    controller: Controller, updater: LocalUpdater, tmp_path: Path, app: QApplication
) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    save = controller.window._tool_rows[0].save_btn.click
    assert updater.checks == [False]
    editor.select_globals()
    editor.global_form.set_value(("check_update",), False)
    assert _save_result(editor, save).success
    assert not GlobalConfig.load().check_update

    editor.global_form.set_value(("check_update",), True)
    editor.select_user(editor.session.users[0].key)
    editor.user_detail_card.set_value(("credentials", "token"), "")
    assert not _save_result(editor, save).success
    app.processEvents()
    assert not GlobalConfig.load().check_update
    assert updater.checks == [False]

    editor.user_detail_card.set_value(("credentials", "token"), "test-token")
    assert _save_result(editor, save).success
    app.processEvents()
    assert GlobalConfig.load().check_update
    assert updater.checks == [False, False]


def test_corrupt_config_disables_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "config.json"
    path.write_text("{", encoding="utf-8")
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_FILE", path)
    monkeypatch.setattr(GlobalConfig, "_cache", None)
    assert not Controller._auto_update_check_enabled()


def test_language_changes_only_for_committed_globals(controller: Controller, tmp_path: Path) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    editor.global_form.set_value(("language",), "en_US")
    assert lang.get_language() == "zh_CN"
    assert _save_result(editor, editor.save_users_button.click).success
    assert lang.get_language() == "zh_CN"

    editor.global_form.set_value(("proxy",), "https://127.0.0.1:8080")
    assert not _save_result(editor, editor.save_global_button.click).success
    assert lang.get_language() == "zh_CN"
    editor.global_form.set_value(("proxy",), "")
    editor.request_save(scope=Section.GLOBAL, show_message=False)
    editor.session.set_value(None, ("language",), "lzh")
    editor.finish_pending_operations()
    assert GlobalConfig.load().language == lang.get_language() == "en_US"
    assert editor.session.has_global_changes()
    assert editor.global_form.value(("language",)) == "lzh"


def test_partial_save_defers_language_until_global_retry(controller: Controller, tmp_path: Path) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    editor.global_form.set_value(("language",), "en_US")
    global_file = editor.global_file
    editor.global_file = tmp_path
    save = controller.window._tool_rows[0].save_btn.click
    assert _save_result(editor, save).saved_scopes == {Section.USERS}
    assert lang.get_language() == "zh_CN"
    editor.global_file = global_file
    assert _save_result(editor, save).saved_scopes == {Section.GLOBAL}
    assert lang.get_language() == "en_US"


def test_live_language_preserves_active_window_and_invalid_draft(controller: Controller, app: QApplication) -> None:
    window = controller.window
    editor = window.config_editor
    user_key = editor.session.selected_key
    form = editor.user_detail_card
    path = ("selected_area",)
    form.set_value(path, "1,2,")
    form.field_blurred.emit(path)
    viewer = window.log_viewer
    viewer._level_filter.setCurrentIndex(3)
    viewer._auto_scroll.setChecked(False)
    viewer.append_entry(LogEntry("original log", 20, 1))
    controller.runtime.state_changed.emit(RuntimeState.RUNNING)
    app.processEvents()
    for language in ("en_US", "lzh", "zh_CN"):
        editor.global_form.set_value(("language",), language)
        assert _save_result(editor, editor.save_global_button.click).success
        app.processEvents()
        assert lang.get_language() == language
        assert editor.title_label.text() == tr("config.title")
        assert editor.runtime_hint.text() == tr("config.runtime.account_locked")
        assert not editor.add_user_btn.isEnabled()
        assert editor.session.selected_key == user_key
        assert editor.session.has_users_changes()
        assert form.value(path) == "1,2,"
        assert form._errors[path].text() == tr("config.validation.selected_area_format")
        assert controller.tray.start_action.text() == tr("tray.start")
        assert not controller.tray.start_action.isEnabled()
        assert window._navigation_items[NavigationPage.LOGS].toolTip() == tr("main.nav.logs")
        assert window._capture_item.text() == window._capture_item.toolTip() == tr("capture.title")
        source = form.adapters[("_template_source",)]
        assert isinstance(source, SourceAdapter)
        assert source.capture_button.text() == tr("capture.action")
        for row in window._tool_rows:
            assert row.start_btn.text() == tr("main.action.start")
            assert row.status_label.text() == tr("main.status", state=tr("runtime.state.running"))
            assert row.stop_btn.isEnabled()
        assert viewer._level_filter.currentIndex() == 3
        assert viewer._level_filter.itemText(0) == tr("log.all_levels")
        assert not viewer._auto_scroll.isChecked()
        assert viewer._text.toPlainText() == "original log"
        assert window._about_content is None


@pytest.mark.parametrize("reload", [True, False])
def test_language_change_avoids_rebuilding_users_in_old_language(controller: Controller, reload: bool) -> None:
    editor = controller.window.config_editor
    resets: list[str] = []
    editor.users_list.model().modelReset.connect(lambda: resets.append(lang.get_language()))
    if reload:
        editor.global_file.write_text('{"language":"en_US"}', encoding="utf-8")
        editor.reload_from_disk(Section.GLOBAL)
    else:
        editor.global_form.set_value(("language",), "en_US")
        editor.request_save(scope=Section.GLOBAL, show_message=False)
    editor.finish_pending_operations()
    assert lang.get_language() == "en_US"
    assert len(resets) <= 1
    assert "zh_CN" not in resets
    assert editor.users_list.currentRow() == 0


def test_language_follows_valid_global_reload(controller: Controller) -> None:
    editor = controller.window.config_editor
    editor.global_file.write_text('{"language":"en_US"}', encoding="utf-8")
    editor.reload_from_disk(Section.GLOBAL)
    editor.finish_pending_operations()
    assert lang.get_language() == "en_US"
    assert editor.title_label.text() == tr("config.title")
    editor.global_file.write_text("{", encoding="utf-8")
    editor.reload_from_disk(Section.GLOBAL)
    editor.finish_pending_operations()
    assert lang.get_language() == "en_US"
    assert editor.error_summary.text() == tr("config.load.read_failed", path=editor.global_file)


def test_only_saved_theme_preference_updates_application_theme(controller: Controller, app: QApplication) -> None:
    editor = controller.window.config_editor
    save_global = editor.save_global_button.click
    assert qconfig.themeMode.value == Theme.AUTO

    editor.select_globals()
    editor.global_form.set_value(("theme",), "dark")
    app.processEvents()
    assert qconfig.themeMode.value == Theme.AUTO

    assert _save_result(editor, save_global).success
    app.processEvents()
    assert GlobalConfig.load().theme is ThemeMode.DARK
    assert qconfig.themeMode.value == Theme.DARK

    editor.global_form.set_value(("theme",), "light")
    editor.global_form.set_value(("proxy",), "https://127.0.0.1:8080")
    assert not _save_result(editor, save_global).success
    app.processEvents()
    assert GlobalConfig.load().theme is ThemeMode.DARK
    assert qconfig.themeMode.value == Theme.DARK

    editor.global_form.set_value(("proxy",), "")
    assert _save_result(editor, save_global).success
    app.processEvents()
    assert GlobalConfig.load().theme is ThemeMode.LIGHT
    assert qconfig.themeMode.value == Theme.LIGHT

    editor.global_form.set_value(("theme",), "auto")
    assert _save_result(editor, save_global).success
    app.processEvents()
    assert GlobalConfig.load().theme is ThemeMode.AUTO
    assert qconfig.themeMode.value == Theme.AUTO


def test_apply_configured_theme_falls_back_to_auto_on_corrupt_config(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous_theme = qconfig.themeMode.value
    path = tmp_path / "global.json"
    path.write_text("{", encoding="utf-8")
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_FILE", path)
    monkeypatch.setattr(GlobalConfig, "_cache", None)
    try:
        setTheme(Theme.DARK)
        assert apply_configured_theme() == Theme.AUTO
        assert qconfig.themeMode.value == Theme.AUTO
    finally:
        setTheme(previous_theme)
        app.processEvents()


@pytest.mark.parametrize(("source", "language"), [("window", "zh_CN"), ("tray", "en_US")])
def test_exit_prompt_cancel_save_failure_and_discard(
    controller: Controller, exits: list[str], source: str, language: str, app: QApplication
) -> None:
    editor = controller.window.config_editor
    editor.select_globals()
    editor.global_form.set_value(("proxy",), "http://localhost:8080")
    trigger = (
        controller.window._tool_rows[0].exit_btn.click
        if source == "window"
        else controller.tray.contextMenu().actions()[-1].trigger
    )
    previous = lang.get_language()
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(message.record["message"]), diagnose=False)
    try:
        lang.set_language(language)
        trigger()
        dialog = _dialog()
        trigger()
        assert _dialog() is dialog
        assert dialog.save_button.isDefault()
        assert dialog.windowTitle() == tr("dialog.unsaved.title")
        assert dialog.contentLabel.text() == tr("dialog.unsaved.content")
        assert dialog.save_button.text() == tr("dialog.unsaved.save")
        assert dialog.discard_button.text() == tr("dialog.unsaved.discard")
        assert dialog.cancel_button.text() == tr("common.cancel")
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        app.processEvents()
        assert QApplication.activeModalWidget() is None
        assert not exits

        trigger()
        result = _save_result(editor, _dialog().save_button.click)
        assert not result.success
        assert editor.has_unsaved_changes()
        assert not exits

        trigger()
        _dialog().discard_button.click()
        assert exits == [source]
        assert any(f"GUI exit accepted; source={source}" in text for text in messages)
        assert any(f"GUI exit blocked by unsaved configuration; source={source}" in text for text in messages)
    finally:
        logger.remove(sink)
        lang.set_language(previous)


def test_start_with_saved_https_proxy(controller: Controller, tmp_path: Path, app: QApplication) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    assert _save_result(editor, lambda: editor.request_save(show_message=False, scope=Section.USERS)).success
    editor.global_file.write_text('{"proxy":"https://127.0.0.1:10809"}', encoding="utf-8")
    editor.reload_from_disk(Section.GLOBAL)
    editor.finish_pending_operations()
    assert not editor.has_unsaved_changes()
    assert editor.status_label.text() == tr("config.status.saved_invalid")
    assert editor.error_summary.text() == tr("config.errors.count", count=1)
    assert not controller.window.findChildren(InfoBar)
    result = _save_result(editor, controller.window._tool_rows[0].start_btn.click)
    app.processEvents()
    assert result.error == tr("config.validation.proxy_https")
    assert editor.global_form._errors[("proxy",)].text() == result.error
    assert QApplication.focusWidget() is editor.global_form.adapters[("proxy",)].control
    assert editor.status_label.text() == tr("config.status.saved_invalid")
    assert editor.error_button.text() == tr("config.errors.locate")
    assert editor.error_summary.text() == tr("config.errors.count", count=1)
    (bar,) = controller.window.findChildren(InfoBar)
    assert bar.contentLabel.text() == tr("controller.invalid_config.content", count=1)
    editor.global_form.set_value(("proxy",), "http://127.0.0.1:10809")
    assert not editor.error_summary.isVisible()
    assert not editor.error_button.isVisible()
    assert editor.status_label.text() == tr("config.status.modified")


def test_start_failure_focuses_invalid_field(controller: Controller, tmp_path: Path, app: QApplication) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    editor.user_detail_card.set_value(("credentials", "token"), "")
    editor.select_globals()
    result = _save_result(editor, controller.window._tool_rows[0].start_btn.click)
    app.processEvents()
    assert not result.success
    assert QApplication.focusWidget() is editor.user_detail_card.adapters[("credentials", "token")].control


def test_successful_save_and_inline_update_restart(
    controller: Controller, tmp_path: Path, updater: LocalUpdater, exits: list[str]
) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    updater._set_state(UpdateState.READY)
    controller.updates.handle_update_action()
    assert not exits
    result = _save_result(editor, _dialog().save_button.click)
    assert result.success
    assert exits == ["update_restart"]
    assert QApplication.activeModalWidget() is None


def test_failure_notifications_follow_visibility_and_preferences(
    controller: Controller, app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller.runtime.user_failed.emit("failed-user")
    app.processEvents()
    (bar,) = controller.window.findChildren(InfoBar)
    assert "failed-user" in bar.contentLabel.text()
    messages: list[str] = []
    monkeypatch.setattr(controller.tray, "showMessage", lambda _title, text, *_args: messages.append(text))
    config = GlobalConfig.model_construct(disable_notifications=True)
    monkeypatch.setattr(GlobalConfig, "_cache", config)
    controller.window.close()
    controller.runtime.user_failed.emit("hidden-user")
    assert not messages
    config.disable_notifications = False
    controller.runtime.user_failed.emit("hidden-user")
    assert messages == [tr("controller.runtime.user_failed", identifier="hidden-user")]


@pytest.mark.parametrize("terminal", [RuntimeState.STOPPED, RuntimeState.ERROR])
def test_runtime_account_lock_preserves_drafts(controller: Controller, tmp_path: Path, terminal: RuntimeState) -> None:
    from app.schemas import WplaceCredentials

    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    assert _save_result(editor, editor.save_users_button.click).success
    card = editor.user_detail_card
    controller.runtime.state_changed.emit(RuntimeState.RUNNING)
    editor.reload_users_button.click()
    editor.finish_pending_operations()
    editor.select_globals()
    editor.select_user(editor.session.users[0].key)
    assert not editor.add_user_btn.isEnabled()
    assert not editor.remove_user_btn.isEnabled()
    assert editor.global_form.isEnabled()
    assert editor.save_users_button.isEnabled()
    for path in (("identifier",), ("credentials", "token"), ("credentials", "cf_clearance")):
        control = card.adapters[path].control
        before = card.value(path)
        QTest.keyClicks(control, "blocked")
        assert card.value(path) == before
    controller.runtime.state_changed.emit(RuntimeState.STOPPING)
    assert not editor.add_user_btn.isEnabled()
    assert not editor.remove_user_btn.isEnabled()
    user = UsersConfig.load().users[0]
    updated = WplaceCredentials.model_validate({"token": "new-value", "cf_clearance": "new-cookie"})
    assert UsersConfig.update_credentials(user.identifier, updated, expected=user.credentials)
    card.set_value(("template", "alias"), "next-run")
    controller.runtime.state_changed.emit(terminal)
    assert editor.add_user_btn.isEnabled()
    assert editor.remove_user_btn.isEnabled()
    assert card.value(("credentials", "token")) == "new-value"
    assert card.value(("credentials", "cf_clearance")) == "new-cookie"
    assert card.value(("template", "alias")) == "next-run"
    assert editor.session.has_users_changes()
    card.set_value(("template", "alias"), user.template.alias or "")
    assert not editor.session.has_users_changes()
    QTest.keyClicks(card.adapters[("identifier",)].control, "x")
    assert editor.session.has_users_changes()


def test_stop_with_save_result_in_flight(controller: Controller, tmp_path: Path) -> None:
    from app.schemas import WplaceCredentials

    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    assert _save_result(editor, editor.save_users_button.click).success
    controller.runtime.state_changed.emit(RuntimeState.RUNNING)
    editor.user_detail_card.set_value(("template", "alias"), "next-run")
    editor.save_users_button.click()
    worker = editor._operations._worker
    assert worker is not None
    assert worker.wait(5000)
    user = UsersConfig.load().users[0]
    updated = WplaceCredentials.model_validate({"token": "after-save"})
    assert UsersConfig.update_credentials(user.identifier, updated, expected=user.credentials)
    controller.runtime.state_changed.emit(RuntimeState.STOPPED)
    editor.finish_pending_operations()
    assert editor.user_detail_card.value(("credentials", "token")) == "after-save"
    assert not editor.has_unsaved_changes()


def test_dialogs_activate_focused_button_on_return(app: QApplication) -> None:
    confirm_no = ConfirmDialog("T", "C")
    try:
        confirm_no.show()
        assert confirm_no.yes_button.text() == tr("common.ok")
        assert confirm_no.no_button.text() == tr("common.cancel")
        confirm_no.yes_button.setFocus()
        app.processEvents()
        QTest.keyClick(confirm_no.yes_button, Qt.Key.Key_Return)
        app.processEvents()
        assert confirm_no.result() == int(confirm_no.DialogCode.Accepted)
    finally:
        confirm_no.close()
        confirm_no.deleteLater()

    confirm_yes = ConfirmDialog("T", "C", yes_text="Yes", no_text="No", default_yes=True)
    try:
        confirm_yes.show()
        assert confirm_yes.yes_button.text() == "Yes"
        assert confirm_yes.no_button.text() == "No"
        confirm_yes.no_button.setFocus()
        app.processEvents()
        QTest.keyClick(confirm_yes.no_button, Qt.Key.Key_Return)
        app.processEvents()
        assert confirm_yes.result() == int(confirm_yes.DialogCode.Rejected)
    finally:
        confirm_yes.close()
        confirm_yes.deleteLater()

    for attr, expected in (("discard_button", "discard"), ("cancel_button", "cancel"), ("save_button", "save")):
        choices: list[str] = []
        dialog = UnsavedChangesDialog(None, on_result=choices.append)
        try:
            dialog.show()
            button = getattr(dialog, attr)
            button.setFocus()
            app.processEvents()
            QTest.keyClick(button, Qt.Key.Key_Return)
            app.processEvents()
            assert choices == [expected]
        finally:
            dialog.close()
            dialog.deleteLater()
            app.processEvents()


def test_tool_row_preserves_status_style_across_theme_switches(app: QApplication) -> None:
    previous_theme = qconfig.themeMode.value
    host = QWidget()
    tool_row = ToolRowWidget(
        host,
        lambda: None,
        lambda: None,
        lambda: None,
        lambda: None,
    )
    try:
        tool_row.set_runtime_state(RuntimeState.RUNNING)
        setTheme(Theme.DARK)
        app.processEvents()
        assert "#ffa7f3d0" in tool_row.status_label.styleSheet().lower()
        assert tool_row.status_label.font().weight() == QFont.Weight.DemiBold

        setTheme(Theme.LIGHT)
        app.processEvents()
        assert "#ff065f46" in tool_row.status_label.styleSheet().lower()
        assert tool_row.status_label.font().weight() == QFont.Weight.DemiBold
    finally:
        setTheme(previous_theme)
        host.close()
        host.deleteLater()
        app.processEvents()
