import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import override

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, Qt, QTimer
from PySide6.QtGui import QFont, QIcon, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import InfoBar, Theme, qconfig, setTheme

from app import const
from app.config import GlobalConfig, ThemeMode, UsersConfig
from app.gui.capture import CaptureDialog
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.forms.adapters import SourceAdapter
from app.gui.config.persistence import SaveResult
from app.gui.config.sections import Section
from app.gui.config.template import ShareDialog
from app.gui.controller import Controller
from app.gui.logging import LogBridge, LogEntry
from app.gui.runtime import RuntimeState, TaskRuntime
from app.gui.shell import ToolRowWidget
from app.gui.shell.main_window import NavigationPage
from app.gui.state import GUIState
from app.gui.theme import apply_configured_theme
from app.gui.update import ReleaseNotesCache, UpdateState
from app.gui.update.controller import GuiUpdateController
from app.gui.update.scheduler import AutoUpdateScheduler
from app.gui.widgets import ConfirmDialog, UnsavedChangesDialog
from app.i18n import lang, tr
from app.log import logger
from app.version import get_app_version
from app.wplace.progress import PaintPhase, PaintSnapshot, WaitReason
from tests.config.gui.helpers import wait_for_editor, wait_until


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
    app: QApplication, _isolated_config: None, monkeypatch: pytest.MonkeyPatch, exits: list[str], updater: LocalUpdater
) -> Iterator[Controller]:
    monkeypatch.setattr("app.gui.update.scheduler._INITIAL_DELAY_MS", 0)
    state = GUIState(last_seen_version=get_app_version())
    controller = Controller(
        window_state=state.main_window,
        notes_cache=ReleaseNotesCache(state, on_persist=lambda: None),
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=AutoUpdateScheduler(updater),
        tray_available=True,
        on_exit=exits.append,
    )
    monkeypatch.setattr(controller.tray, "show", lambda: None)
    monkeypatch.setattr(controller.runtime, "start", lambda: pytest.fail("Unexpected painter start"))
    previous_theme = qconfig.themeMode.value
    previous_language = lang.get_language()
    try:
        controller.start()
        wait_for_editor(controller.window.config_editor)
        controller.window.config_editor._sidebar.add_user_btn.click()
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
    editor._header.reload_global_button.click()
    assert not editor.is_busy
    assert editor.global_form.value(("check_update",)) is False
    assert editor.session.has_global_changes()
    assert editor._header.status_label.text() == tr("config.status.modified")
    assert editor._header.save_global_button.isEnabled()
    assert editor._header.reload_global_button.isEnabled()
    assert editor._header.save_users_button.isEnabled()
    assert editor._header.reload_users_button.isEnabled()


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
    assert [result.issues[0].message for result in results] == [tr("config.save.busy")]
    assert editor.session.has_global_changes()


def test_capture_without_accounts_keeps_current_page_and_blocks_tray(
    controller: Controller, exits: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    window = controller.window
    editor = window.config_editor
    monkeypatch.setattr(ConfirmDialog, "ask", staticmethod(lambda *_args, **_kwargs: True))
    editor._sidebar.remove_user_btn.click()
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
    editor._sidebar.add_user_btn.click()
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
    assert [result.issues[0].message for result in results] == [tr("config.save.busy")]
    assert not exits
    assert not editor.is_busy
    assert editor.session.selected_key == first.key


def test_tray_start_uses_saved_account_and_opens_logs(
    controller: Controller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = controller.window
    editor = window.config_editor
    _configure(editor, tmp_path)
    editor.user_detail_card.set_value(("identifier",), "renamed")
    starts: list[str] = []

    def start() -> bool:
        starts.append(UsersConfig.load().users[0].identifier)
        return True

    monkeypatch.setattr(controller.runtime, "start", start)
    assert _save_result(editor, controller.tray.start_action.trigger).success
    assert starts == ["renamed"]
    assert window.stackedWidget.currentWidget() is window.logs_page


def test_status_follows_committed_accounts_and_keeps_the_running_threshold(
    controller: Controller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = controller.window
    assert window.stackedWidget.currentWidget() is window.config_page
    editor = window.config_editor
    _configure(editor, tmp_path)
    form = editor.user_detail_card
    form.set_value(("identifier",), "  alpha  ")
    form.set_value(("min_paint_charges",), "40")
    window.switchTo(window.status_page)
    page = window._status_content
    assert page is not None
    assert page._table.rowCount() == 0
    assert page._open_config_btn.isVisible()
    page._open_config_btn.click()
    assert window.stackedWidget.currentWidget() is window.config_page
    window.switchTo(window.status_page)
    editor.global_form.set_value(("language",), "en_US")
    const.GLOBAL_CONFIG_FILE.mkdir()
    assert _save_result(editor, lambda: editor.request_save(show_message=False)).saved_scopes == {Section.USERS}
    const.GLOBAL_CONFIG_FILE.rmdir()
    assert page._cell(0, 0).text() == "alpha"
    form.set_value(("identifier",), "draft")
    form.set_value(("min_paint_charges",), "0")
    assert not _save_result(editor, lambda: editor.request_save(show_message=False)).success
    assert page._cell(0, 0).text() == "alpha"
    form.set_value(("min_paint_charges",), "45")

    def start() -> bool:
        controller.runtime.state_changed.emit(RuntimeState.RUNNING)
        return True

    monkeypatch.setattr(controller.runtime, "start", start)
    assert _save_result(editor, window._tool_rows[1].start_btn.click).success
    assert window.stackedWidget.currentWidget() is window.status_page
    assert page._cell(0, 0).text() == "draft"
    controller.runtime.progress_changed.emit(
        controller.runtime.generation,
        PaintSnapshot(identifier="draft", minimum=45, phase=PaintPhase.WAITING, reason=WaitReason.INTERVAL, deadline=1),
    )
    form.set_value(("min_paint_charges",), "80")
    assert _save_result(editor, lambda: editor.request_save(show_message=False)).success
    (active,) = page._accounts
    assert active.minimum == 45
    controller.runtime.state_changed.emit(RuntimeState.STOPPED)
    (stopped,) = page._accounts
    assert stopped.minimum == 80
    assert stopped.snapshot is not None
    assert stopped.snapshot.deadline is None


def test_shutdown_drains_save_without_starting(
    controller: Controller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    starts: list[bool] = []
    monkeypatch.setattr(controller.runtime, "start", lambda: starts.append(True) or True)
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


@pytest.mark.usefixtures("_isolated_config")
def test_corrupt_config_disables_checks() -> None:
    const.GLOBAL_CONFIG_FILE.write_text("{", encoding="utf-8")
    assert not Controller._auto_update_check_enabled()


def test_language_changes_only_for_committed_globals(controller: Controller, tmp_path: Path) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    editor.global_form.set_value(("language",), "en_US")
    assert lang.get_language() == "zh_CN"
    assert _save_result(editor, editor._header.save_users_button.click).success
    assert lang.get_language() == "zh_CN"

    editor.global_form.set_value(("proxy",), "https://127.0.0.1:8080")
    assert not _save_result(editor, editor._header.save_global_button.click).success
    assert lang.get_language() == "zh_CN"
    editor.global_form.set_value(("proxy",), "")
    editor.request_save(scope=Section.GLOBAL, show_message=False)
    editor.session.set_value(None, ("language",), "lzh")
    wait_for_editor(editor)
    assert GlobalConfig.load().language == lang.get_language() == "en_US"
    assert editor.session.has_global_changes()
    assert editor.global_form.value(("language",)) == "lzh"


def test_partial_save_defers_language_until_global_retry(controller: Controller, tmp_path: Path) -> None:
    editor = controller.window.config_editor
    _configure(editor, tmp_path)
    editor.global_form.set_value(("language",), "en_US")
    const.GLOBAL_CONFIG_FILE.mkdir()
    save = controller.window._tool_rows[0].save_btn.click
    assert _save_result(editor, save).saved_scopes == {Section.USERS}
    assert lang.get_language() == "zh_CN"
    const.GLOBAL_CONFIG_FILE.rmdir()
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
        assert _save_result(editor, editor._header.save_global_button.click).success
        app.processEvents()
        assert lang.get_language() == language
        assert editor._header.title_label.text() == tr("config.title")
        assert editor._runtime_banner.label.text() == tr("config.runtime.account_locked")
        assert not editor._sidebar.add_user_btn.isEnabled()
        assert editor.session.selected_key == user_key
        assert editor.session.has_users_changes()
        assert form.value(path) == "1,2,"
        assert form._errors[path].text() == tr("config.validation.selected_area_format")
        assert controller.tray.start_action.text() == tr("tray.start")
        assert not controller.tray.start_action.isEnabled()
        assert window._navigation_items[NavigationPage.STATUS].toolTip() == tr("main.nav.status")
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
    editor._sidebar.users_list.model().modelReset.connect(lambda: resets.append(lang.get_language()))
    if reload:
        const.GLOBAL_CONFIG_FILE.write_text('{"language":"en_US"}', encoding="utf-8")
        editor.reload_from_disk(Section.GLOBAL)
    else:
        editor.global_form.set_value(("language",), "en_US")
        editor.request_save(scope=Section.GLOBAL, show_message=False)
    wait_for_editor(editor)
    assert lang.get_language() == "en_US"
    assert len(resets) <= 1
    assert "zh_CN" not in resets
    assert editor._sidebar.users_list.currentRow() == 0


def test_language_follows_valid_global_reload(controller: Controller) -> None:
    editor = controller.window.config_editor
    const.GLOBAL_CONFIG_FILE.write_text('{"language":"en_US"}', encoding="utf-8")
    editor.reload_from_disk(Section.GLOBAL)
    wait_for_editor(editor)
    assert lang.get_language() == "en_US"
    assert editor._header.title_label.text() == tr("config.title")
    const.GLOBAL_CONFIG_FILE.write_text("{", encoding="utf-8")
    editor.reload_from_disk(Section.GLOBAL)
    wait_for_editor(editor)
    assert lang.get_language() == "en_US"
    assert editor.error_summary.text() == tr("config.load.read_failed", path=const.GLOBAL_CONFIG_FILE)


def test_only_saved_theme_preference_updates_application_theme(controller: Controller, app: QApplication) -> None:
    editor = controller.window.config_editor
    save_global = editor._header.save_global_button.click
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


@pytest.mark.usefixtures("_isolated_config")
def test_apply_configured_theme_falls_back_to_auto_on_corrupt_config(app: QApplication) -> None:
    previous_theme = qconfig.themeMode.value
    const.GLOBAL_CONFIG_FILE.write_text("{", encoding="utf-8")
    try:
        setTheme(Theme.DARK)
        apply_configured_theme()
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
    const.GLOBAL_CONFIG_FILE.write_text('{"proxy":"https://127.0.0.1:10809"}', encoding="utf-8")
    editor.reload_from_disk(Section.GLOBAL)
    wait_for_editor(editor)
    assert not editor.has_unsaved_changes()
    assert editor._header.status_label.text() == tr("config.status.saved_invalid")
    assert editor.error_summary.text() == tr("config.errors.count", count=1)
    assert not controller.window.findChildren(InfoBar)
    result = _save_result(editor, controller.window._tool_rows[0].start_btn.click)
    app.processEvents()
    assert result.issues[0].message == tr("config.validation.proxy_https")
    assert editor.global_form._errors[("proxy",)].text() == result.issues[0].message
    assert QApplication.focusWidget() is editor.global_form.adapters[("proxy",)].control
    assert editor._header.status_label.text() == tr("config.status.saved_invalid")
    assert editor.error_button.text() == tr("config.errors.locate")
    assert editor.error_summary.text() == tr("config.errors.count", count=1)
    (bar,) = controller.window.findChildren(InfoBar)
    assert bar.contentLabel.text() == tr("controller.invalid_config.content", count=1)
    editor.global_form.set_value(("proxy",), "http://127.0.0.1:10809")
    assert not editor.error_summary.isVisible()
    assert not editor.error_button.isVisible()
    assert editor._header.status_label.text() == tr("config.status.modified")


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
    assert _save_result(editor, editor._header.save_users_button.click).success
    card = editor.user_detail_card
    controller.runtime.state_changed.emit(RuntimeState.RUNNING)
    editor._header.reload_users_button.click()
    wait_for_editor(editor)
    editor.select_globals()
    editor.select_user(editor.session.users[0].key)
    assert not editor._sidebar.add_user_btn.isEnabled()
    assert not editor._sidebar.remove_user_btn.isEnabled()
    assert editor.global_form.isEnabled()
    assert editor._header.save_users_button.isEnabled()
    for path in (("identifier",), ("credentials", "token"), ("credentials", "cf_clearance")):
        control = card.adapters[path].control
        before = card.value(path)
        QTest.keyClicks(control, "blocked")
        assert card.value(path) == before
    controller.runtime.state_changed.emit(RuntimeState.STOPPING)
    assert not editor._sidebar.add_user_btn.isEnabled()
    assert not editor._sidebar.remove_user_btn.isEnabled()
    user = UsersConfig.load().users[0]
    updated = WplaceCredentials.model_validate({"token": "new-value", "cf_clearance": "new-cookie"})
    assert UsersConfig.update_credentials(user.identifier, updated, expected=user.credentials)
    card.set_value(("template", "alias"), "next-run")
    controller.runtime.state_changed.emit(terminal)
    assert editor._sidebar.add_user_btn.isEnabled()
    assert editor._sidebar.remove_user_btn.isEnabled()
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
    assert _save_result(editor, editor._header.save_users_button.click).success
    controller.runtime.state_changed.emit(RuntimeState.RUNNING)
    editor.user_detail_card.set_value(("template", "alias"), "next-run")
    editor._header.save_users_button.click()
    worker = editor._operations._worker
    assert worker is not None
    assert worker.wait(5000)
    user = UsersConfig.load().users[0]
    updated = WplaceCredentials.model_validate({"token": "after-save"})
    assert UsersConfig.update_credentials(user.identifier, updated, expected=user.credentials)
    controller.runtime.state_changed.emit(RuntimeState.STOPPED)
    wait_for_editor(editor)
    assert editor.user_detail_card.value(("credentials", "token")) == "after-save"
    assert not editor.has_unsaved_changes()


def test_dialogs_activate_focused_button_on_return(app: QApplication) -> None:
    for accept in (False, True):
        confirm = ConfirmDialog("T", "C", yes_text="Remove" if accept else None)
        try:
            confirm.show()
            app.processEvents()
            assert confirm.yes_button.text() == ("Remove" if accept else tr("common.ok"))
            assert confirm.no_button.text() == tr("common.cancel")
            assert confirm.no_button.isDefault()
            target = confirm.yes_button if accept else confirm.no_button
            target.setFocus()
            app.processEvents()
            QTest.keyClick(target, Qt.Key.Key_Return)
            app.processEvents()
            expected = confirm.DialogCode.Accepted if accept else confirm.DialogCode.Rejected
            assert confirm.result() == int(expected)
            assert not confirm.isVisible()
        finally:
            confirm.close()
            confirm.deleteLater()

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
