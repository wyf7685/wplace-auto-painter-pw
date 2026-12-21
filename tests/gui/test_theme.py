import gc
import os
from collections.abc import Iterator
from weakref import ref

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import BodyLabel, Theme, qconfig, setTheme

from app.gui.config.feedback import ErrorBanner
from app.gui.release_notes.browser import StyledMarkdownBrowser
from app.gui.theme import (
    BANNER_PALETTES,
    DIVIDER,
    DIVIDER_SUBTLE,
    PILL_PALETTES,
    SURFACE_SUBTLE,
    TEXT_MUTED,
    TEXT_PRIMARY,
    ThemeContext,
    bind_theme,
    set_label_color,
)
from app.i18n import tr_lazy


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


def test_markdown_placeholder_updates_foreground_across_themes(app: QApplication) -> None:
    browser = StyledMarkdownBrowser()
    browser.set_markdown("", empty_placeholder=tr_lazy("update.release_notes.empty"))
    try:
        setTheme(Theme.LIGHT)
        app.processEvents()
        light_fg = browser.document().begin().begin().fragment().charFormat().foreground().color().name()
        assert light_fg == "#57606a"
        assert "color: #24292f;" in browser.styleSheet()

        setTheme(Theme.DARK)
        app.processEvents()
        dark_fg = browser.document().begin().begin().fragment().charFormat().foreground().color().name()
        assert dark_fg == "#9ca3af"
        assert "color: #e6edf3;" in browser.styleSheet()
    finally:
        browser.close()


def test_theme_context_resolves_semantic_tokens_and_label_colors(app: QApplication) -> None:
    light = ThemeContext(dark=False, accent="#009faa")
    dark = ThemeContext(dark=True, accent="#009faa")
    assert light.text_primary == TEXT_PRIMARY.light
    assert dark.text_primary == TEXT_PRIMARY.dark
    assert light.text_muted == TEXT_MUTED.light
    assert dark.text_muted == TEXT_MUTED.dark
    assert light.divider == DIVIDER.light
    assert dark.divider == DIVIDER.dark
    assert light.divider_subtle == DIVIDER_SUBTLE.light
    assert dark.divider_subtle == DIVIDER_SUBTLE.dark
    assert light.surface_subtle == SURFACE_SUBTLE.light
    assert dark.surface_subtle == SURFACE_SUBTLE.dark
    assert set(PILL_PALETTES) == {"neutral", "info", "success", "warning", "error"}
    assert set(BANNER_PALETTES) == {"neutral", "warning", "error"}

    label = BodyLabel("muted")
    set_label_color(label, TEXT_MUTED)
    try:
        setTheme(Theme.LIGHT)
        app.processEvents()
        assert f"#ff{TEXT_MUTED.light.lstrip('#').lower()}" in label.styleSheet().lower()

        setTheme(Theme.DARK)
        app.processEvents()
        assert f"#ff{TEXT_MUTED.dark.lstrip('#').lower()}" in label.styleSheet().lower()
    finally:
        label.deleteLater()
