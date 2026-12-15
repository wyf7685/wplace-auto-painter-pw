import os
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QIcon
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

import app.config as config_module
import app.gui.config.editor as editor_module
import app.gui.update.controller as update_module
import app.gui.update.coordinator as controller_module
import app.update.service as service_module
from app.config import GlobalConfig, UsersConfig
from app.gui.about_page import AboutPage
from app.gui.controller import Controller
from app.gui.logging import LogBridge
from app.gui.main_window import MainWindow
from app.gui.release_notes.browser import StyledMarkdownBrowser, is_safe_https_url
from app.gui.release_notes.dialog import ReleaseNotesDialog
from app.gui.release_notes.parsing import extract_release_summary, parse_release_sections, preprocess_release_markdown
from app.gui.runtime import TaskRuntime
from app.gui.state import GUIState
from app.gui.update.controller import GuiUpdateController
from app.gui.update.model import UpdateSnapshot, UpdateState
from app.gui.update.scheduler import AutoUpdateScheduler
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

    page.set_update_state(UpdateSnapshot("available", "1.2.3", "## Highlights\n\n- Faster updates"))
    assert "1.2.3" in page.update_card.button.text()
    assert page.update_card.button.isEnabled()
    assert not page.release_notes_card.isHidden()
    assert "1.2.3" in page.release_notes_title.text()
    assert "Highlights" in page.release_notes_browser.toPlainText()
    assert "Faster updates" in page.release_notes_browser.toPlainText()

    page.update_card.clicked.emit()
    assert invoked == [True]

    page.set_update_state(UpdateSnapshot("downloading", "1.2.3", "## Highlights\n\n- Faster updates"))
    assert not page.update_progress_bar.isHidden()
    assert page.update_progress_bar.value() == 0
    page.set_update_progress(50, 100)
    assert "50%" in page.update_card.contentLabel.text()
    assert page.update_progress_bar.value() == 50
    assert not page.update_card.button.isEnabled()

    page.set_update_state(UpdateSnapshot("ready", "1.2.3", "## Highlights\n\n- Faster updates"))
    assert page.update_progress_bar.isHidden()
    assert not page.release_notes_card.isHidden()

    page.set_update_state(UpdateSnapshot("current"))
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
        window.set_update_state(UpdateSnapshot("downloading", "1.2.3", "## Changes", "2.0.0"))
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

        window.set_update_state(UpdateSnapshot("ready", "1.2.3", "## Changes"))
        window.set_update_progress(99, 100)
        assert "2.0.0" not in page.update_card.contentLabel.text()
        assert page.update_progress_bar.isHidden()
        assert "Changes" in page.release_notes_browser.toPlainText()
        dialog = window.show_release_notes_dialog(UpdateSnapshot("ready", "1.2.3", "Old"))
        url = "https://example.com/releases/v2.0.0"
        window.set_update_state(UpdateSnapshot("available", "2.0.0", "New", release_url=url))
        assert dialog._snapshot.release_url == url
        assert "New" in dialog.notes_browser.toPlainText()
        dialog.close()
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
            page.set_update_state(UpdateSnapshot(state, "0.3.0", "Bridge notes", "0.4.0"))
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
        page.set_update_state(UpdateSnapshot("available", "0.4.0", "", "0.4.0"))
        assert page.update_card.contentLabel.text() == tr("update.state.available", version="0.4.0")
        assert "Bridge notes" not in page.release_notes_browser.toPlainText()
    finally:
        lang.set_language(previous)
        page.deleteLater()
        app.processEvents()


def _finish_worker(updater: GuiUpdateController) -> None:
    pending = updater.snapshot
    worker = updater._thread
    assert worker is not None
    worker.join(timeout=5)
    assert not worker.is_alive()
    # A completed worker must not expose new metadata before the GUI commits the result.
    assert updater.snapshot == pending
    updater.check(notify_errors=True)
    assert updater._thread is worker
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


@pytest.mark.parametrize("stage", ["downloaded", "backup", "handed_off", "rechecked"])
def test_download_uses_saved_proxy_and_discards_only_unclaimed_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prepared: PreparedUpdate, stage: str
) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(update_module, "IS_FROZEN", True)
    monkeypatch.setattr(service_module, "UPDATES_DIR", tmp_path)
    monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig())
    monkeypatch.setattr(UpdateService, "check", lambda _self: prepared.info)
    root = tmp_path / "transaction"
    payload = root / "staging" / service_module.APP_NAME
    payload.mkdir(parents=True)
    unrelated = tmp_path / "other"
    unrelated.mkdir()
    proxies: list[str | None] = []

    def prepare(service: UpdateService, info: UpdateInfo, _progress: object) -> PreparedUpdate:
        proxies.append(service._client._proxy)
        return PreparedUpdate(info, root / "app.zip", payload, prepared.package_manifest)

    monkeypatch.setattr(UpdateService, "prepare", prepare)
    updater = GuiUpdateController()
    updater.check(notify_errors=True)
    _finish_worker(updater)
    monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig(proxy="localhost:8080"))
    updater.download()
    if stage == "backup":
        (root / "backup").mkdir()
    elif stage == "handed_off":
        _finish_worker(updater)
        monkeypatch.setattr(UpdateService, "launch_helper", lambda _self, _update: None)
        updater.install()
        _finish_worker(updater)
    elif stage == "rechecked":
        _finish_worker(updater)
        updater.check(notify_errors=True)
        _finish_worker(updater)
        assert not root.exists()
    updater.close()
    app.processEvents()
    assert proxies == ["http://localhost:8080"]
    assert root.exists() == (stage in {"backup", "handed_off"})
    assert unrelated.is_dir()


def test_update_errors_omit_signed_queries_and_credentials() -> None:
    error = RuntimeError("Failed https://user:secret@example.com/file?signature=private")
    for message in (update_module._error_detail(error), str(update_module._log_exception(error))):
        assert "example.com/file" in message
        assert "private" not in message
        assert "secret" not in message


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
    notes_started = threading.Event()
    notes_finished = threading.Event()
    finish_notes = threading.Event()

    def fetch(_service: UpdateService, _version: str) -> tuple[str, str]:
        notes_started.set()
        assert finish_notes.wait(5)
        notes_finished.set()
        raise RuntimeError("offline")

    monkeypatch.setattr(UpdateService, "fetch_release_notes", fetch)

    def launch(_service: UpdateService, update: PreparedUpdate) -> None:
        assert update is prepared
        attempts.append(threading.current_thread())
        if len(attempts) == 1:
            entered.set()
            assert release.wait(timeout=5)
            raise MigrationPendingError("internal migration detail")
        assert notes_finished.is_set()

    monkeypatch.setattr(UpdateService, "launch_helper", launch)
    updater = GuiUpdateController()
    exits: list[tuple[str, threading.Thread]] = []
    errors: list[str] = []
    controller = Controller(
        gui_state=GUIState(),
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
            controller.updates.handle_update_action()
            _finish_worker(updater)
            assert "0.4.0" in page.update_card.button.text()
            assert "0.5.0" in page.update_card.contentLabel.text()
            controller.updates.handle_update_action()
            _finish_worker(updater)
            assert updater.state == "ready"
            if attempt == 1:
                updater.fetch_installed_release_notes("0.3.0")
                assert notes_started.wait(5)
            controller.updates.handle_update_action()
            if attempt == 1:
                finish_notes.set()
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


def test_markdown_preprocessing_sections_summary_and_styles() -> None:
    app = QApplication.instance() or QApplication([])
    raw = (
        "## 升级说明 (NEW!!!)\n\n"
        "> [!WARNING]\n"
        "> 从 v0.2.x 升级前请备份 `data/config.json` 与 `@not_mention` 和 `#999`。\n\n"
        "- 感谢 @wyf7685 修复 #34，详情见 [GitHub Releases](https://example.com/releases)。\n\n"
        "```json\n"
        '{"user": "@inside_fence", "issue": "#12"}\n'
        "```\n\n"
        "## 新功能\n\n"
        "- 支持逐跳升级与弹窗阅读 https://github.com/example/repo/pull/34 "
        "和 https://github.com/other/ext/commit/78f374b6ecacd0691836874bcd39df4da1aa27a5。\n\n"
        "**完整变更**：https://github.com/example/repo/compare/v0.2.7...v0.3.0。\n"
    )
    processed, alerts = preprocess_release_markdown(raw, repository_url="https://github.com/example/repo")
    assert alerts == {0: "warning"}
    assert "[@wyf7685](https://github.com/wyf7685)" in processed
    assert "[#34](https://github.com/example/repo/issues/34)" in processed
    assert "[#34](https://github.com/example/repo/pull/34)" in processed
    assert (
        "[`other/ext@78f374b`](https://github.com/other/ext/commit/78f374b6ecacd0691836874bcd39df4da1aa27a5)。"
        in processed
    )
    assert "[`v0.2.7...v0.3.0`](https://github.com/example/repo/compare/v0.2.7...v0.3.0)。" in processed
    assert "`@not_mention`" in processed
    assert "`#999`" in processed
    assert '"@inside_fence"' in processed
    assert '"#12"' in processed
    assert "(NEW!!!)" not in processed

    sections = parse_release_sections(raw, all_title="All")
    assert [section.title for section in sections] == ["All", "升级说明", "新功能"]
    assert sections[0].markdown == raw.strip()
    assert "data/config.json" in sections[1].markdown
    assert "data/config.json" not in sections[2].markdown

    summary = extract_release_summary(raw, max_lines=1)
    assert "data/config.json" in summary
    assert "[!WARNING]" not in summary
    assert "##" not in summary

    browser = StyledMarkdownBrowser()
    browser.resize(640, 420)
    browser.show()
    browser.set_markdown(raw)
    app.processEvents()
    plain = browser.toPlainText()
    assert "升级说明" in plain
    assert "data/config.json" in plain
    assert "v0.2.7...v0.3.0" in plain
    assert "github.com/example/repo/compare" not in plain

    found_code_pill: QRectF | None = None
    found_link_pill: QRectF | None = None
    block = browser.document().begin()
    while block.isValid():
        rect = browser.document().documentLayout().blockBoundingRect(block)
        for pill_rect, is_link in browser._collect_inline_code_pills(block, rect):
            if is_link:
                found_link_pill = pill_rect
            elif found_code_pill is None:
                found_code_pill = pill_rect
        block = block.next()
    assert found_code_pill is not None
    assert found_link_pill is not None

    rendered = browser.viewport().grab().toImage()
    bg_pixel = rendered.pixelColor(2, 2).rgb()
    sample_x = max(0, min(rendered.width() - 1, round(found_code_pill.left() + 1.5)))
    sample_y = max(0, min(rendered.height() - 1, round(found_code_pill.top() + 2.0)))
    assert rendered.pixelColor(sample_x, sample_y).rgb() != bg_pixel
    browser.deleteLater()
    app.processEvents()


def test_release_notes_browser_blocks_local_links_and_paints_quotes() -> None:
    app = QApplication.instance() or QApplication([])
    browser = StyledMarkdownBrowser()
    try:
        browser.resize(480, 260)
        browser.set_markdown("[Read Config](pyproject.toml)\n\n> Normal quote\n\n> [!WARNING]\n> Critical warning!")
        browser.show()
        app.processEvents()
        cursor = browser.document().find("Read Config")
        cursor.setPosition(cursor.selectionStart() + 2)
        QTest.mouseClick(
            browser.viewport(),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            browser.cursorRect(cursor).center(),
        )
        app.processEvents()
        assert browser.toPlainText().startswith("Read Config")
        plan = browser._build_paint_plan(QPointF(0.0, 0.0), 260.0, dark=False)
        assert [color.name() for _, color in plan.quote_bars] == ["#d0d7de", "#bf8700"]
        browser.set_markdown("> [!WARNING]\n> Warning\n\n> Normal\n\n> Another\n\n> [!CAUTION]\n> Caution")
        app.processEvents()
        plan = browser._build_paint_plan(QPointF(0.0, 0.0), 260.0, dark=False)
        assert [color.name() for _, color in plan.quote_bars] == ["#bf8700", "#d0d7de", "#d0d7de", "#bf8700"]
    finally:
        browser.deleteLater()
        app.processEvents()


def test_release_notes_dialog_sections_progress_and_dismissal() -> None:
    app = QApplication.instance() or QApplication([])
    actions: list[str] = []
    notes = "## 升级说明\n\n- 先备份 `data/config.json`\n\n## 其他改动\n\n- 优化性能"
    host = QWidget()
    host.resize(960, 680)
    dialog = ReleaseNotesDialog(
        host,
        UpdateSnapshot("available", "0.3.0", notes, "0.4.0"),
        on_update=lambda: actions.append("triggered"),
    )
    try:
        assert not dialog.section_tabs.isHidden()
        assert dialog.section_count == 3
        assert not dialog._bridge_banner.isHidden()
        assert "0.4.0" in dialog._bridge_text_label.text()

        dialog.select_section(2)
        assert "优化性能" in dialog.notes_browser.toPlainText()
        assert "data/config.json" not in dialog.notes_browser.toPlainText()

        dismissals: list[tuple[str, bool]] = []
        dialog.dismissal_changed.connect(lambda version, checked: dismissals.append((version, checked)))
        dialog.do_not_remind_checkbox.setChecked(True)
        assert dismissals == [("0.3.0", True)]

        dialog.yesButton.click()
        assert actions == ["triggered"]

        selected_text = dialog.notes_browser.toPlainText()
        dialog.set_update_state(UpdateSnapshot("downloading", "0.3.0"))
        assert dialog.notes_browser.toPlainText() == selected_text
        assert not dialog.yesButton.isEnabled()
        dialog.set_update_progress(40, 100)
        assert not dialog.progress_bar.isHidden()
        assert dialog.progress_bar.value() == 40
        assert "40%" in dialog._bridge_text_label.text()

        dialog.set_update_state(UpdateSnapshot("ready", "0.3.0", notes, "0.4.0"))
        assert dialog.progress_bar.isHidden()
        assert dialog.yesButton.isEnabled()
        dialog.yesButton.click()
        assert actions == ["triggered", "triggered"]
    finally:
        dialog.deleteLater()
        host.deleteLater()
        app.processEvents()


def test_release_notes_host_preserves_installed_dialog_across_tray_hide() -> None:
    app = QApplication.instance() or QApplication([])
    noop = lambda *_a, **_k: None  # noqa: E731
    win = MainWindow(
        QIcon(),
        latest_log_sequence=lambda: 0,
        on_start=noop,
        on_stop=noop,
        on_save=noop,
        on_update=noop,
        on_exit=noop,
        on_show_release_notes=noop,
    )
    try:
        win.show()
        app.processEvents()
        win.show_release_notes_dialog(UpdateSnapshot("current", "0.3.1", "Loading..."), installed_mode=True)
        win.hide()
        app.processEvents()
        assert win.has_open_installed_notes_dialog
        reused = win.release_notes.show(
            UpdateSnapshot("available", "0.3.2", "Upgrade notes"),
            installed=False,
            dismissed_version="0.3.2",
            progress=None,
        )
        win.show()
        app.processEvents()
        active_dialogs = [d for d in win.findChildren(ReleaseNotesDialog) if not d.is_closing]
        assert len(active_dialogs) == 1
        assert reused.do_not_remind_checkbox.isChecked()
    finally:
        win.allow_exit()
        win.close()
        win.deleteLater()
        app.processEvents()


def test_proactive_notification_tray_deferral_and_first_boot_popup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig.model_construct(check_update=False))
    monkeypatch.setattr(UsersConfig, "_cache", UsersConfig.model_construct(users=[]))
    for mod in (config_module, editor_module):
        monkeypatch.setattr(mod, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
        monkeypatch.setattr(mod, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    monkeypatch.setattr(controller_module, "get_app_version", lambda: "0.2.6")
    state = GUIState()

    updater = GuiUpdateController()
    updater._state = "idle"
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
        controller.window.config_editor.finish_pending_save()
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
        updater._set_state("available")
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
        updater._set_state("available")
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
    updater2._state = "idle"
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
        controller2.window.config_editor.finish_pending_save()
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
    monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig.model_construct(check_update=True))
    monkeypatch.setattr(UsersConfig, "_cache", UsersConfig.model_construct(users=[]))
    for mod in (config_module, editor_module):
        monkeypatch.setattr(mod, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
        monkeypatch.setattr(mod, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    monkeypatch.setattr(controller_module, "get_app_version", lambda: "0.3.0")
    monkeypatch.setattr(update_module, "IS_FROZEN", False)
    monkeypatch.setattr(UpdateService, "__init__", lambda _self: None)
    fetched: list[str] = []
    gate = threading.Event()

    def fetch_notes(_service: UpdateService, version: str) -> tuple[str, str]:
        fetched.append(version)
        assert gate.wait(timeout=5)
        return "## 升级说明\n\n- 拆分 `data/config.json`", "https://example.com/releases/tag/v0.3.0"

    monkeypatch.setattr(UpdateService, "fetch_release_notes", fetch_notes)
    state = GUIState()

    updater = GuiUpdateController()
    assert updater.state == "unsupported"
    controller = Controller(
        gui_state=state,
        icon=QIcon(),
        bridge=LogBridge(),
        runtime=TaskRuntime(),
        updater=updater,
        scheduler=AutoUpdateScheduler(updater),
        tray_available=False,
        on_exit=lambda _src: None,
        fetch_installed_notes_on_startup=True,
    )
    try:
        controller.start()
        controller.window.config_editor.finish_pending_save()
        notes_worker = updater._notes_thread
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
            updater._set_state("available")
            if action in {"minimize", "modal"}:
                assert controller.updates.notifications.banner is None
            else:
                assert controller.updates.notifications.banner is not None
            if action == "download":
                controller.updates.show_release_notes()
                updater._set_state("downloading")
                updater.progress_changed.emit(42, 100)
        gate.set()
        if notes_worker is not None:
            notes_worker.join(timeout=5)
        app.processEvents()

        assert fetched == ["0.3.0"]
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
            assert controller.updates.notifications.banner is None
            dialog.accept()
            for _ in range(150):
                banner = controller.updates.notifications.banner
                if banner is not None and banner.isVisible():
                    break
                QTest.qWait(20)
            assert controller.updates.notifications.banner is not None
            assert controller.updates.notifications.banner.isVisible()
            if action == "notification":
                controller.updates.show_release_notes(installed=True)
                reopened_notes = window.release_notes.current
                assert reopened_notes is not None
                reopened_notes.accept()
                QTest.qWait(300)
                assert controller.updates.notifications.banner is None
            return
        dialog.close()
        app.processEvents()

        controller.window.switchTo(controller.window.about_page)
        about = controller.window._about_content
        assert about is not None
        assert not about.current_release_notes_button.isHidden()
        about.current_release_notes_button.click()
        app.processEvents()
        reopened = controller.window.release_notes.current
        assert reopened is not None
        assert len(fetched) == 1
        assert "data/config.json" in reopened.notes_browser.toPlainText()
    finally:
        gate.set()
        controller.close()
        app.processEvents()


def test_dialog_reuse_update_callback_and_manual_fetch_error_or_dismiss(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig.model_construct(check_update=False))
    monkeypatch.setattr(UsersConfig, "_cache", UsersConfig.model_construct(users=[]))
    for mod in (config_module, editor_module):
        monkeypatch.setattr(mod, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
        monkeypatch.setattr(mod, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    monkeypatch.setattr(controller_module, "get_app_version", lambda: "0.3.1")
    monkeypatch.setattr(UpdateService, "__init__", lambda _self: None)

    gate = threading.Event()
    should_fail = True

    def slow_fetch(_service: UpdateService, _version: str) -> tuple[str, str]:
        assert gate.wait(timeout=5)
        if should_fail:
            raise RuntimeError("network offline")
        return "## Notes\n\n- Fixed", "https://example.com/releases/tag/v0.3.1"

    monkeypatch.setattr(UpdateService, "fetch_release_notes", slow_fetch)
    updater = GuiUpdateController()
    updater._state = "idle"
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
        controller.window.config_editor.finish_pending_save()
        app.processEvents()

        # 1) Failed manual fetch replaces loading state in open dialog.
        controller.updates.show_release_notes(installed=True)
        dialog = controller.window.release_notes.current
        assert dialog is not None
        gate.set()
        worker = updater._notes_thread
        if worker is not None:
            worker.join(timeout=5)
        app.processEvents()
        assert "network offline" in dialog.notes_browser.toPlainText()

        # 2) Reusing open installed-notes dialog for an available update enables update action.
        updater._state = "available"
        dialog = controller.window.show_release_notes_dialog(UpdateSnapshot("available", "0.4.0", "## Upgrade"))
        assert dialog.yesButton.isEnabled()
        dialog.yesButton.click()
        assert downloads == [True]
        dialog.close()
        app.processEvents()

        # 3) Closing manual loading dialog before slow fetch completes does not reopen it.
        gate.clear()
        should_fail = False
        controller.updates.show_release_notes(installed=True)
        closing_dialog = controller.window.release_notes.current
        assert closing_dialog is not None
        closing_dialog.close()
        app.processEvents()
        gate.set()
        worker2 = updater._notes_thread
        if worker2 is not None:
            worker2.join(timeout=5)
        app.processEvents()
        assert controller.window.release_notes.current is None or controller.window.release_notes.current.is_closing
    finally:
        gate.set()
        controller.close()
        app.processEvents()


@pytest.mark.parametrize("url", ["file:///tmp/notes", "https://user:pass@example.com/", "https://example.com/\npath"])
def test_release_links_reject_unsafe_urls(url: str) -> None:
    assert not is_safe_https_url(url)
    assert is_safe_https_url("https://github.com/example/releases")


def test_closing_updater_waits_for_download_and_rejects_new_work() -> None:
    app = QApplication.instance() or QApplication([])
    updater = GuiUpdateController()
    started = threading.Event()
    finished = threading.Event()

    def download() -> update_module._Failed:
        started.set()
        assert updater._closing.wait(5)
        try:
            updater._report_progress(1, 2)
        except InterruptedError:
            finished.set()
        return update_module._Failed(None)

    updater._start_operation("test-download", "downloading", download)
    assert started.wait(5)
    updater.close()
    assert finished.is_set()
    app.processEvents()
    updater._start_operation("unexpected", "checking", download)
    assert updater._thread is None


def test_failed_dialog_open_keeps_first_boot_pending(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from app.gui.state import CachedReleaseNotes

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(GlobalConfig, "_cache", GlobalConfig(check_update=False))
    monkeypatch.setattr(UsersConfig, "_cache", None)
    for mod in (config_module, editor_module):
        monkeypatch.setattr(mod, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
        monkeypatch.setattr(mod, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    monkeypatch.setattr(controller_module, "get_app_version", lambda: "1.0.0")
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
