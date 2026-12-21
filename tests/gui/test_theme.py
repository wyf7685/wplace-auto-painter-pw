import gc
import os
from collections.abc import Iterator
from weakref import ref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import Theme, qconfig, setTheme

from app.gui.config.feedback import ErrorBanner
from app.gui.release_notes.browser import StyledMarkdownBrowser
from app.gui.theme import ThemeContext, bind_theme


@pytest.fixture
def app() -> Iterator[QApplication]:
    instance = QApplication.instance() or QApplication([])
    assert isinstance(instance, QApplication)
    previous = qconfig.themeMode.value
    try:
        setTheme(Theme.LIGHT)
        yield instance
    finally:
        setTheme(previous)


@pytest.mark.usefixtures("app")
def test_theme_binding_stops_at_native_destruction() -> None:
    changes: list[bool] = []

    class Probe(QWidget):
        def _apply_theme(self, theme: ThemeContext) -> None:
            changes.append(theme.dark)

    widget = Probe()
    bind_theme(widget)
    assert changes == [False]
    setTheme(Theme.DARK)
    assert changes == [False, True]
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)
    setTheme(Theme.LIGHT)
    assert changes == [False, True]


@pytest.mark.usefixtures("app")
def test_theme_binding_does_not_retain_unparented_widget() -> None:
    widget = ErrorBanner()
    reference = ref(widget)
    del widget
    gc.collect()
    assert reference() is None


def test_theme_switch_preserves_markdown_view(app: QApplication) -> None:
    browser = StyledMarkdownBrowser()
    browser.resize(400, 180)
    browser.set_markdown("\n\n".join(f"Paragraph **{i}**" for i in range(60)))
    browser.show()
    try:
        app.processEvents()
        cursor = browser.textCursor()
        cursor.setPosition(120)
        cursor.setPosition(129, QTextCursor.MoveMode.KeepAnchor)
        browser.setTextCursor(cursor)
        selected = cursor.selectedText()
        scroll = browser.verticalScrollBar().value()
        assert selected
        assert scroll > 0
        light = browser.grab().toImage().pixelColor(20, 20)
        for mode in (Theme.DARK, Theme.LIGHT, Theme.AUTO):
            setTheme(mode)
            app.processEvents()
            assert browser.textCursor().selectedText() == selected
            assert browser.verticalScrollBar().value() == scroll
            if mode != Theme.AUTO:
                assert (browser.grab().toImage().pixelColor(20, 20) != light) == (mode == Theme.DARK)
    finally:
        browser.close()
