import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.gui.about_page import AboutPage
from app.gui.main_window import MainWindow
from app.gui.update.model import UpdateSnapshot, UpdateState
from app.i18n import lang, tr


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


@pytest.mark.parametrize("language", lang.supported_languages)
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
            assert content == tr(f"update.intermediate.{state}", version="0.3.0", latest="0.4.0", percent=100)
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
