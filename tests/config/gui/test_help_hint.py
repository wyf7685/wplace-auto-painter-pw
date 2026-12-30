import os
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if os.name == "nt":
    os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ["WINDIR"]) / "Fonts"))

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QEnterEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QHBoxLayout, QScrollArea, QVBoxLayout, QWidget
from qfluentwidgets import TeachingTip

import app.gui.config.editor.widget as editor_module
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.help_hint import HelpHintButton
from app.i18n import tr, tr_lazy


@pytest.fixture
def qapp() -> Iterator[QApplication]:
    app_instance = QApplication.instance()
    app = app_instance if isinstance(app_instance, QApplication) else QApplication([])
    yield app
    HelpHintButton.close_tip()
    app.processEvents()


def _enter(button: HelpHintButton) -> None:
    # Keep real timer delivery without waiting for the user-facing hover delay.
    button._hover_timer.setInterval(0)
    button.enterEvent(QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1)))


def _leave(button: HelpHintButton) -> None:
    button.leaveEvent(QEvent(QEvent.Type.Leave))


def _visible_tips(root: QWidget) -> list[TeachingTip]:
    return [tip for tip in root.findChildren(TeachingTip) if tip.isVisible()]


def _assert_button_input_clear(app: QApplication, button: HelpHintButton) -> None:
    for tip in _visible_tips(button.window()):
        target_rect = QRect(tip.mapFromGlobal(button.mapToGlobal(QPoint())), button.size())
        overlap = tip.rect().intersected(target_rect)
        if not overlap.isEmpty():
            assert not tip.mask().isEmpty()
            assert not tip.mask().intersects(overlap)
    # The offscreen plugin ignores native window masks; native smoke verifies actual hit testing.
    if app.platformName() != "offscreen":
        for point in (button.rect().topLeft(), button.rect().center(), button.rect().bottomRight()):
            assert app.widgetAt(button.mapToGlobal(point)) is button


def _click_button_at_position(app: QApplication, button: HelpHintButton) -> None:
    _assert_button_input_clear(app, button)
    position = button.mapToGlobal(button.rect().center())
    target = button if app.platformName() == "offscreen" else app.widgetAt(position)
    assert target is button
    QTest.mouseClick(target, Qt.MouseButton.LeftButton, pos=target.mapFromGlobal(position))


def _cleanup(root: QWidget) -> None:
    HelpHintButton.close_tip()
    root.close()
    root.deleteLater()
    app = QApplication.instance()
    if isinstance(app, QApplication):
        app.processEvents()


def test_help_hint_opens_on_hover_and_closes_on_click(qapp: QApplication) -> None:
    host = QWidget()
    button = HelpHintButton(tr_lazy("config.fields.users.selected_area.help"), host)
    layout = QHBoxLayout(host)
    layout.addWidget(button)
    host.resize(320, 160)
    host.move(40, 0)
    host.show()
    qapp.processEvents()
    try:
        _enter(button)
        assert _visible_tips(host) == []
        qapp.processEvents()
        assert len(_visible_tips(host)) == 1

        _assert_button_input_clear(qapp, button)
        host.move(60, 240)
        host.resize(host.width() + 40, host.height() + 20)
        qapp.processEvents()
        assert len(_visible_tips(host)) == 1

        _click_button_at_position(qapp, button)
        qapp.processEvents()
        assert _visible_tips(host) == []

        _enter(button)
        qapp.processEvents()
        assert _visible_tips(host) == []

        _click_button_at_position(qapp, button)
        qapp.processEvents()
        assert _visible_tips(host) == []

        _leave(button)
        _enter(button)
        qapp.processEvents()
        assert len(_visible_tips(host)) == 1
    finally:
        _cleanup(host)


def test_help_hint_switches_and_closes_for_outside_press_or_scroll(qapp: QApplication) -> None:
    host = QWidget()
    scroll = QScrollArea(host)
    content = QWidget()
    content_layout = QVBoxLayout(content)
    first = HelpHintButton(tr_lazy("config.fields.proxy.help"), content)
    second = HelpHintButton(tr_lazy("config.fields.users.selected_area.help"), content)
    outside = QWidget(content)
    outside.setFixedSize(40, 40)
    content_layout.addWidget(first)
    content_layout.addWidget(second)
    content_layout.addWidget(outside)
    content_layout.addSpacing(600)
    scroll.setWidget(content)
    scroll.setWidgetResizable(True)
    layout = QVBoxLayout(host)
    layout.addWidget(scroll)
    host.resize(360, 180)
    host.show()
    qapp.processEvents()
    try:
        QTest.mouseClick(first, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert [tip.view.contentLabel.text() for tip in _visible_tips(host)] == [tr("config.fields.proxy.help")]

        _leave(first)
        _enter(second)
        qapp.processEvents()
        assert [tip.view.contentLabel.text() for tip in _visible_tips(host)] == [
            tr("config.fields.users.selected_area.help")
        ]

        QTest.mouseClick(outside, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert _visible_tips(host) == []

        _leave(second)
        _enter(second)
        qapp.processEvents()
        assert len(_visible_tips(host)) == 1
        bar = scroll.verticalScrollBar()
        assert bar is not None
        assert bar.maximum() > 0
        bar.setValue(bar.maximum())
        qapp.processEvents()
        assert _visible_tips(host) == []
    finally:
        _cleanup(host)


@pytest.mark.parametrize("same_window", [True, False])
def test_config_scroll_dismisses_only_same_window_help(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    same_window: bool,
) -> None:
    monkeypatch.setattr(editor_module, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
    monkeypatch.setattr(editor_module, "USERS_CONFIG_FILE", tmp_path / "users.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    editor = ConfigEditorWidget()
    editor.resize(960, 360)
    editor.show()
    scrolling_editor = editor if same_window else ConfigEditorWidget()
    editor.finish_pending_operations()
    scrolling_editor.finish_pending_operations()
    scrolling_editor.resize(960, 360)
    scrolling_editor.show()
    editor.select_globals()
    scrolling_editor.select_globals()
    qapp.processEvents()
    try:
        proxy = next(
            button
            for button in editor.findChildren(HelpHintButton)
            if button.help_text.key == "config.fields.proxy.help"
        )
        _enter(proxy)
        qapp.processEvents()
        assert len(_visible_tips(editor)) == 1

        scroll = scrolling_editor.global_form.findChild(QScrollArea)
        assert scroll is not None
        bar = scroll.verticalScrollBar()
        assert bar is not None
        assert bar.maximum() > bar.value()
        bar.setValue(bar.maximum())
        qapp.processEvents()
        assert len(_visible_tips(editor)) == (0 if same_window else 1)
    finally:
        if scrolling_editor is not editor:
            _cleanup(scrolling_editor)
        _cleanup(editor)
