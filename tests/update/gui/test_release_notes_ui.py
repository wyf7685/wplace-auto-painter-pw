import pytest
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QIcon
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from app.gui.release_notes.browser import StyledMarkdownBrowser, is_safe_https_url
from app.gui.release_notes.dialog import ReleaseNotesDialog
from app.gui.release_notes.parsing import (
    AlertKind,
    extract_release_summary,
    parse_release_sections,
    preprocess_release_markdown,
)
from app.gui.shell import MainWindow
from app.gui.update.model import DownloadProgress, UpdateSnapshot, UpdateState
from app.i18n import tr


def test_alert_marker_recognizes_ascii_case_without_matching_unicode_lookalikes() -> None:
    processed, alerts = preprocess_release_markdown("> [!tIp] First\n\n> [!TİP] Second")
    assert alerts == {0: AlertKind.TIP}
    assert "[!TİP] Second" in processed


def test_release_sections_distinguish_default_and_literal_titles() -> None:
    assert parse_release_sections("Plain notes")[0].title is None
    sections = parse_release_sections("## All\nFirst\n## Fixes\nSecond")
    assert [section.title for section in sections] == [None, "All", "Fixes"]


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
    assert alerts == {0: AlertKind.WARNING}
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

    sections = parse_release_sections(raw)
    assert [section.title for section in sections] == [None, "升级说明", "新功能"]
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


@pytest.mark.parametrize(
    "initial", [UpdateSnapshot(UpdateState.CHECKING, "0.3.7"), UpdateSnapshot(UpdateState.AVAILABLE, "0.3.6")]
)
def test_release_notes_click_keeps_pressed_action_and_target(initial: UpdateSnapshot) -> None:
    app = QApplication.instance() or QApplication([])
    host = QWidget()
    host.resize(960, 680)
    actions: list[str] = []
    dialog = ReleaseNotesDialog(host, initial, on_update=lambda: actions.append("download"))
    try:
        host.show()
        dialog.show()
        app.processEvents()
        button = dialog.yesButton
        QTest.mousePress(button, Qt.MouseButton.LeftButton)
        assert button.isDown()
        dialog.set_update_state(UpdateSnapshot(UpdateState.AVAILABLE, "0.3.7"))
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
        assert not actions
        assert dialog.isVisible()
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert actions == ["download"]
    finally:
        dialog.deleteLater()
        host.deleteLater()
        app.processEvents()


def test_release_notes_dialog_sections_progress_and_dismissal() -> None:
    app = QApplication.instance() or QApplication([])
    actions: list[str] = []
    notes = "## 升级说明\n\n- 先备份 `data/config.json`\n\n## 其他改动\n\n- 优化性能"
    host = QWidget()
    host.resize(960, 680)
    dialog = ReleaseNotesDialog(
        host,
        UpdateSnapshot(UpdateState.AVAILABLE, "0.3.0", notes, "0.4.0"),
        on_update=lambda: actions.append("triggered"),
    )
    try:
        assert not dialog.section_tabs.isHidden()
        assert dialog.section_count == 3
        assert not dialog._bridge_banner.isHidden()
        assert "0.4.0" in dialog._bridge_banner.label.text()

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
        dialog.set_update_state(UpdateSnapshot(UpdateState.DOWNLOADING, "0.3.0"))
        assert dialog.notes_browser.toPlainText() == selected_text
        assert not dialog.yesButton.isEnabled()
        dialog.set_update_progress(DownloadProgress(40, 100))
        assert not dialog.progress_bar.isHidden()
        assert dialog.progress_bar.value() == 40
        assert "40%" in dialog._bridge_banner.label.text()
        dialog.download_details.size_label.ensurePolished()
        assert dialog.download_details.size_label.font().pixelSize() == 12
        progress_layout = dialog._progress_box.layout()
        assert progress_layout is not None
        assert progress_layout.spacing() < dialog.viewLayout.spacing()
        dialog.set_update_progress(DownloadProgress(100, 100))
        banner = dialog._bridge_banner.label.text()
        assert banner == tr("update.intermediate.verifying", version="0.3.0", latest="0.4.0")
        assert "0.3.0" in banner
        assert "0.4.0" in banner
        assert "%" not in banner
        assert dialog._snapshot.state is UpdateState.DOWNLOADING

        dialog.set_update_state(UpdateSnapshot(UpdateState.READY, "0.3.0", notes, "0.4.0"))
        assert dialog.progress_bar.isHidden()
        assert dialog.download_details.isHidden()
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
        win.show_release_notes_dialog(UpdateSnapshot(UpdateState.CURRENT, "0.3.1", "Loading..."), installed_mode=True)
        win.hide()
        app.processEvents()
        assert win.has_open_installed_notes_dialog
        reused = win.release_notes.show(
            UpdateSnapshot(UpdateState.AVAILABLE, "0.3.2", "Upgrade notes"),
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


@pytest.mark.parametrize("url", ["file:///tmp/notes", "https://user:pass@example.com/", "https://example.com/\npath"])
def test_release_links_reject_unsafe_urls(url: str) -> None:
    assert not is_safe_https_url(url)
    assert is_safe_https_url("https://github.com/example/releases")
