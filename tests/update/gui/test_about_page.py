import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from app.gui.release_notes.dialog import ReleaseNotesDialog
from app.gui.shell import AboutPage, MainWindow
from app.gui.update.model import DownloadProgress, UpdateSnapshot, UpdateState
from app.i18n import lang, tr, tr_lazy


@pytest.mark.parametrize("language", lang.supported_languages)
@pytest.mark.parametrize("commit_hash", [None, "abc1234"])
def test_about_card_text_and_layout_on_start_and_language_change(
    monkeypatch: pytest.MonkeyPatch, language: str, commit_hash: str | None
) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("app.gui.shell.about_page.get_commit_hash", lambda: commit_hash)
    previous = lang.get_language()
    lang.set_language(language)
    page = AboutPage(QIcon(), lambda: None, on_show_release_notes=lambda _installed: None)
    try:
        page.resize(960, 720)
        page.show()
        for current in (language, "zh_CN" if language == "en_US" else "en_US"):
            if current != language:
                lang.set_language(current)
                page.retranslate()
            app.processEvents()
            assert page.application_group.titleLabel.text() == tr("about.section.application")
            assert page.update_card.button.text() == tr("update.action.check")
            assert page.repository_card.linkButton.text() == tr("about.open")
            for card, title, content in (
                (page.commit_card, tr("about.commit"), commit_hash or tr("about.commit.unknown")),
                (page.repository_card, tr("about.repository"), tr("about.repository.description")),
                (page.releases_card, tr("update.releases"), tr("about.releases.description")),
                (page.license_card, tr("about.license"), tr("about.license.description")),
                (page.update_card, tr("update.title"), tr("update.state.idle")),
            ):
                assert card.titleLabel.text() == title
                assert card.contentLabel.text() == content
                assert card.contentLabel.isVisible()
                assert card.titleLabel.geometry().bottom() < card.contentLabel.geometry().top()
                assert card.contentLabel.geometry().bottom() < card.height()
    finally:
        lang.set_language(previous)
        page.close()
        page.deleteLater()
        app.processEvents()


def test_download_click_requires_the_target_seen_at_press() -> None:
    app = QApplication.instance() or QApplication([])
    actions: list[str] = []
    page = AboutPage(
        QIcon(), lambda: actions.append(page.update_card.button.text()), on_show_release_notes=lambda _installed: None
    )
    page.set_update_state(UpdateSnapshot(UpdateState.AVAILABLE, "1.2.3"))
    page.show()
    app.processEvents()
    button = page.update_card.button
    try:
        QTest.mousePress(button, Qt.MouseButton.LeftButton)
        assert button.isDown()
        page.set_update_state(UpdateSnapshot(UpdateState.AVAILABLE, "1.2.4"))
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
        assert not actions
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert actions == [tr("update.action.download", version="1.2.4")]
    finally:
        page.close()
        app.processEvents()


def test_update_card_state_and_action() -> None:
    app = QApplication.instance() or QApplication([])
    invoked: list[bool] = []
    opened: list[bool] = []
    page = AboutPage(QIcon(), lambda: invoked.append(True), on_show_release_notes=opened.append)
    assert page.update_progress_bar.isHidden()
    assert page.release_notes_card.isHidden()

    page.set_update_state(UpdateSnapshot(UpdateState.AVAILABLE, "1.2.3", "## Highlights\n\n- Faster updates"))
    assert "1.2.3" in page.update_card.button.text()
    assert page.update_card.button.isEnabled()
    assert not page.release_notes_card.isHidden()
    assert "1.2.3" in page.release_notes_title.text()
    assert "Highlights" in page.release_notes_browser.toPlainText()
    assert "Faster updates" in page.release_notes_browser.toPlainText()
    assert not page.expand_release_notes_button.isHidden()
    page.expand_release_notes_button.click()
    page.set_current_release_notes_available(True)
    page.current_release_notes_button.click()
    assert opened == [False, True]

    page.update_card.button.click()
    assert invoked == [True]

    page.set_update_state(UpdateSnapshot(UpdateState.DOWNLOADING, "1.2.3", "## Highlights\n\n- Faster updates"))
    assert not page.update_progress_bar.isHidden()
    assert page.update_progress_bar.value() == 0
    page.set_update_progress(DownloadProgress(50, 100))
    page.download_details.size_label.ensurePolished()
    page.update_card.contentLabel.ensurePolished()
    assert page.download_details.size_label.font().pixelSize() == page.update_card.contentLabel.font().pixelSize()
    assert page.update_card.vBoxLayout.spacing() == 0
    assert "#primaryButton:disabled" in page.update_card.styleSheet()
    assert page.download_details.speed_label.text() == "--"
    assert "50%" in page.update_card.contentLabel.text()
    assert page.update_progress_bar.value() == 50
    assert not page.update_card.button.isEnabled()

    page.set_update_state(UpdateSnapshot(UpdateState.READY, "1.2.3", "## Highlights\n\n- Faster updates"))
    assert page.update_progress_bar.isHidden()
    assert not page.release_notes_card.isHidden()

    page.set_update_state(UpdateSnapshot(UpdateState.CURRENT))
    assert page.release_notes_card.isHidden()

    page.deleteLater()
    app.processEvents()


def test_retranslate_keeps_download_and_selected_release_section() -> None:
    app = QApplication.instance() or QApplication([])
    previous = lang.get_language()
    lang.set_language("zh_CN")
    actions: list[bool] = []
    page = AboutPage(QIcon(), lambda: actions.append(True), on_show_release_notes=lambda _installed: None)
    notes = "## First\n\nOld\n\n## Second\n\n> [!WARNING]\n> Keep this text"
    snapshot = UpdateSnapshot(UpdateState.AVAILABLE, "1.2.3", notes, "2.0.0")
    dialog = ReleaseNotesDialog(page, snapshot, on_update=lambda: actions.append(True))
    try:
        dialog.select_section(2)
        dialog.notes_browser.selectAll()
        dialog.do_not_remind_checkbox.setChecked(True)
        dialog.dismissal_changed.connect(lambda _version, checked: actions.append(checked))
        lang.set_language("en_US")
        dialog.retranslate()
        assert dialog.do_not_remind_checkbox.isChecked()
        assert dialog.do_not_remind_checkbox.text() == tr("update.release_notes.do_not_remind")
        assert dialog.section_tabs.items["section-0"].text() == tr("update.release_notes.all_sections")
        assert dialog.title_label.text() == tr("update.release_notes.title", version="1.2.3")
        assert "First" not in dialog.notes_browser.toPlainText()
        assert tr("update.alert.warning") in dialog.notes_browser.toPlainText()
        assert tr("update.alert.warning") in dialog.notes_browser.textCursor().selectedText()

        downloading = UpdateSnapshot(UpdateState.DOWNLOADING, "1.2.3", notes, "2.0.0")
        page.set_update_state(downloading)
        dialog.set_update_state(downloading)
        progress = DownloadProgress(3 * 1024**2, 4 * 1024**2, 512 * 1024)
        page.set_update_progress(progress)
        dialog.set_update_progress(progress)
        dialog.notes_browser.setTextCursor(dialog.notes_browser.document().find("Keep this text"))
        lang.set_language("zh_CN")
        page.retranslate()
        dialog.retranslate()
        expected = tr("update.intermediate.downloading", version="1.2.3", latest="2.0.0", percent=75)
        assert page.description_label.text() == tr("about.description")
        assert page.update_card.contentLabel.text() == dialog._bridge_banner.label.text() == expected
        assert page.update_progress_bar.value() == dialog.progress_bar.value() == 75
        for details in (page.download_details, dialog.download_details):
            assert details.size_label.text() == "3.00 MiB / 4.00 MiB"
            assert details.speed_label.text() == "512.0 KiB/s"
        assert dialog.status_label.text() == tr("update.state.downloading", version="1.2.3", percent=75)
        assert not dialog.yesButton.isEnabled()
        assert dialog.notes_browser.textCursor().selectedText() == "Keep this text"
        assert tr("update.alert.warning") in page.release_notes_browser.toPlainText()
        assert actions == []
        for view in (page, dialog):
            view.set_update_progress(DownloadProgress(999, 1000, 0))
            assert view.download_details.speed_label.text() == "0 B/s"
        assert page.update_progress_bar.value() == dialog.progress_bar.value() == 99
        for view in (page, dialog):
            view.set_update_progress(DownloadProgress(1000, 1000))
            assert view.download_details.speed_label.isHidden()
            assert view.download_details.size_label.text() == "1000 B / 1000 B"
        lang.set_language("en_US")
        page.retranslate()
        dialog.retranslate()
        expected = tr("update.intermediate.verifying", version="1.2.3", latest="2.0.0")
        assert page.update_card.contentLabel.text() == dialog._bridge_banner.label.text() == expected
        assert dialog.status_label.text() == tr("update.state.verifying")
        assert page.update_card.button.text() == dialog.yesButton.text() == tr("update.action.verifying")
        assert page.update_progress_bar.value() == dialog.progress_bar.value() == 100
    finally:
        lang.set_language(previous)
        page.deleteLater()
        app.processEvents()


def test_empty_release_notes_retranslate_until_cleared() -> None:
    app = QApplication.instance() or QApplication([])
    previous = lang.get_language()
    page = AboutPage(QIcon(), lambda: None, on_show_release_notes=lambda _installed: None)
    browser = page.release_notes_browser
    try:
        lang.set_language("zh_CN")
        page.set_update_state(UpdateSnapshot(UpdateState.AVAILABLE, "1.2.3", "  "))
        assert browser.toPlainText() == tr("update.release_notes.empty")
        lang.set_language("en_US")
        page.retranslate()
        assert browser.toPlainText() == tr("update.release_notes.empty")
        browser.clear_markdown()
        lang.set_language("lzh")
        browser.retranslate()
        assert browser.toPlainText() == ""
    finally:
        lang.set_language(previous)
        page.deleteLater()
        app.processEvents()


def test_retranslate_installed_notes_distinguishes_status_from_release_content() -> None:
    app = QApplication.instance() or QApplication([])
    previous = lang.get_language()
    lang.set_language("zh_CN")
    host = QWidget()
    dialog = ReleaseNotesDialog(host, UpdateSnapshot(UpdateState.CURRENT, "1.2.3"), installed_mode=True)
    try:
        dialog.set_installed_status()
        lang.set_language("en_US")
        dialog.retranslate()
        loading = tr("update.release_notes.loading", version="1.2.3")
        assert dialog.notes_browser.toPlainText() == loading
        assert dialog.yesButton.text() == tr("update.release_notes.close")
        detail = tr_lazy("update.error.content", detail="@user #123 [offline](https://example.com)")
        dialog.set_installed_status(detail)
        lang.set_language("zh_CN")
        dialog.retranslate()
        assert dialog.notes_browser.toPlainText() == tr("update.release_notes.load_failed", detail=detail)
        structured = tr_lazy("update.error.http_status", status=404)
        dialog.set_installed_status(structured)
        lang.set_language("en_US")
        dialog.retranslate()
        assert dialog.notes_browser.toPlainText() == tr(
            "update.release_notes.load_failed", detail=tr("update.error.http_status", status=404)
        )
        lang.set_language("zh_CN")
        dialog.retranslate()
        assert dialog.notes_browser.toPlainText() == tr(
            "update.release_notes.load_failed", detail=tr("update.error.http_status", status=404)
        )
        dialog.set_content(UpdateSnapshot(UpdateState.CURRENT, "1.2.3", loading), installed_mode=True, on_update=None)
        lang.set_language("lzh")
        dialog.retranslate()
        assert dialog.notes_browser.toPlainText() == loading
        assert dialog.windowTitle() == tr("update.release_notes.updated_title", version="1.2.3")
    finally:
        lang.set_language(previous)
        host.deleteLater()
        app.processEvents()


# qfluentwidgets/components/navigation/navigation_widget.py:366 `.contains(e.pos())`
# DeprecationWarning: Function: 'QMouseEvent.pos() const' is marked as deprecated
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_about_page_initializes_with_latest_update_state(update_window: tuple[QApplication, MainWindow]) -> None:
    app, window = update_window
    window.set_update_state(UpdateSnapshot(UpdateState.DOWNLOADING, "1.2.3", "## Changes", "2.0.0"))
    window.set_update_progress(DownloadProgress(25, 100, 2 * 1024**2))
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
    assert page.download_details.speed_label.text() == "2.00 MiB/s"
    assert page.download_details.isVisible()
    assert "25%" in page.update_card.contentLabel.text()
    assert "1.2.3" in page.update_card.contentLabel.text()
    assert "2.0.0" in page.update_card.contentLabel.text()

    window.set_update_state(UpdateSnapshot(UpdateState.READY, "1.2.3", "## Changes"))
    window.set_update_progress(DownloadProgress(99, 100))
    assert page.download_details.isHidden()
    assert "2.0.0" not in page.update_card.contentLabel.text()
    assert page.update_progress_bar.isHidden()
    assert "Changes" in page.release_notes_browser.toPlainText()
    dialog = window.show_release_notes_dialog(UpdateSnapshot(UpdateState.READY, "1.2.3", "Old"))
    url = "https://example.com/releases/v2.0.0"
    window.set_update_state(UpdateSnapshot(UpdateState.AVAILABLE, "2.0.0", "New", release_url=url))
    assert dialog._snapshot.release_url == url
    assert "New" in dialog.notes_browser.toPlainText()
    dialog.close()


@pytest.mark.parametrize("language", lang.supported_languages)
def test_intermediate_update_keeps_target_notes_and_latest(language: str) -> None:
    app = QApplication.instance() or QApplication([])
    previous = lang.get_language()
    lang.set_language(language)
    page = AboutPage(QIcon(), lambda: None, on_show_release_notes=lambda _installed: None)
    try:
        states = (UpdateState.AVAILABLE, UpdateState.DOWNLOADING, UpdateState.READY, UpdateState.APPLYING)
        for state in states:
            page.set_update_state(UpdateSnapshot(state, "0.3.0", "Bridge notes", "0.4.0"))
            if state is UpdateState.DOWNLOADING:
                page.set_update_progress(DownloadProgress(1, 0))
                assert "0%" in page.update_card.contentLabel.text()
                page.set_update_progress(DownloadProgress(101, 100))
                assert "100%" in page.update_card.contentLabel.text()
            content = page.update_card.contentLabel.text()
            assert "0.3.0" in content
            assert "0.4.0" in content
            key = state.intermediate_tr_key()
            assert key is not None
            assert content == tr(key, version="0.3.0", latest="0.4.0", percent=100)
            assert "0.4.0" not in page.update_card.button.text()
            assert "0.3.0" in page.release_notes_title.text()
            assert "Bridge notes" in page.release_notes_browser.toPlainText()
            assert page.update_card.button.isEnabled() == (state in (UpdateState.AVAILABLE, UpdateState.READY))
            if state is UpdateState.DOWNLOADING:
                page.set_update_progress(DownloadProgress(100, 100))
                content = page.update_card.contentLabel.text()
                assert content == tr("update.intermediate.verifying", version="0.3.0", latest="0.4.0")
                assert "0.3.0" in content
                assert "0.4.0" in content
                assert "%" not in content
                assert page._snapshot.state is UpdateState.DOWNLOADING
        page.set_update_state(UpdateSnapshot(UpdateState.AVAILABLE, "0.4.0", "", "0.4.0"))
        assert page.update_card.contentLabel.text() == tr("update.state.available", version="0.4.0")
        assert "Bridge notes" not in page.release_notes_browser.toPlainText()
    finally:
        lang.set_language(previous)
        page.deleteLater()
        app.processEvents()
