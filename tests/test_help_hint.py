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
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget
from qfluentwidgets import TeachingTip

import app.gui.config.editor as editor_module
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.help_hint import HelpHintButton, _HelpTipView, help_field_label
from app.i18n import lang, tr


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


def _assert_tip_near_button(tip: TeachingTip, button: HelpHintButton) -> None:
    bubble_rect = QRect(tip.bubble.mapToGlobal(QPoint()), tip.bubble.size())
    button_rect = QRect(button.mapToGlobal(QPoint()), button.size())
    gap = (
        button_rect.top() - bubble_rect.bottom()
        if bubble_rect.bottom() < button_rect.top()
        else bubble_rect.top() - button_rect.bottom()
    )
    assert 0 < gap <= button.height() // 2


def _assert_unwrapped_lines(label: QLabel, line_count: int) -> None:
    """Reject an extra wrapped line without depending on one platform's font padding."""
    spacing = label.fontMetrics().lineSpacing()
    assert spacing > 0
    assert label.height() < spacing * (line_count + 1)


def _cleanup(root: QWidget) -> None:
    HelpHintButton.close_tip()
    root.close()
    root.deleteLater()
    app = QApplication.instance()
    if isinstance(app, QApplication):
        app.processEvents()


def _painted_bounds(widget: QWidget, *, red: bool = False) -> QRect:
    image = widget.grab().toImage()
    points = []
    for y in range(image.height()):
        for x in range(image.width()):
            color = image.pixelColor(x, y)
            painted = color.red() > color.green() + 40 if red else max(color.red(), color.green(), color.blue()) < 240
            if painted:
                points.append(QPoint(x, y))
    assert points
    return QRect(
        QPoint(min(point.x() for point in points), min(point.y() for point in points)),
        QPoint(max(point.x() for point in points), max(point.y() for point in points)),
    )


@pytest.mark.parametrize("language", ["zh_CN", "en_US"])
def test_field_help_icon_tracks_rendered_text_center(qapp: QApplication, language: str) -> None:
    previous_language = lang.get_language()
    host = QWidget()
    host.setStyleSheet("background: white;")
    try:
        lang.set_language(language)
        row = help_field_label(
            "config.fields.users.template.file_id.label", "config.fields.users.template.file_id.help", host
        )
        layout = QVBoxLayout(host)
        layout.addWidget(row)
        label = row.findChild(QLabel)
        button = row.findChild(HelpHintButton)
        assert label is not None
        assert button is not None
        label.setStyleSheet("color: red; background: white;")
        host.show()
        cases = ((label.text(), 14), ("gyp", 14), (tr("config.fields.users.selected_area.label"), 24), ("ID", 12))
        for text, font_size in cases:
            label.setText(text)
            font = label.font()
            font.setPixelSize(font_size)
            label.setFont(font)
            qapp.processEvents()
            qapp.processEvents()
            text_bounds = _painted_bounds(label, red=True)
            icon_bounds = _painted_bounds(button)
            scale = button.devicePixelRatioF()
            text_center = label.y() + (text_bounds.top() + text_bounds.bottom()) / (2 * scale)
            icon_center = button.y() + (icon_bounds.top() + icon_bounds.bottom()) / (2 * scale)
            assert abs(text_center - icon_center) <= 1
            assert abs(icon_bounds.width() - icon_bounds.height()) <= 1
            assert label.height() == button.height()
            if font_size == 24:
                _click_button_at_position(qapp, button)
                qapp.processEvents()
                tip = _visible_tips(host)[0]
                bubble_rect = QRect(tip.bubble.mapToGlobal(QPoint()), tip.bubble.size())
                button_y = button.mapToGlobal(QPoint()).y()
                if bubble_rect.center().y() < button_y:
                    gap = button_y + icon_bounds.top() / scale - (bubble_rect.bottom() + 1)
                else:
                    gap = bubble_rect.top() - (button_y + (icon_bounds.bottom() + 1) / scale)
                assert 0 < gap <= 6
                _click_button_at_position(qapp, button)
                qapp.processEvents()
    finally:
        lang.set_language(previous_language)
        _cleanup(host)


def test_help_hint_opens_on_hover_and_closes_on_click(qapp: QApplication) -> None:
    host = QWidget()
    button = HelpHintButton("config.fields.users.selected_area.help", host)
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
        tips = _visible_tips(host)
        assert len(tips) == 1
        _assert_tip_near_button(tips[0], button)

        _assert_button_input_clear(qapp, button)
        host.move(60, 240)
        host.resize(host.width() + 40, host.height() + 20)
        qapp.processEvents()
        _assert_tip_near_button(tips[0], button)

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
        reopened = _visible_tips(host)
        assert len(reopened) == 1
    finally:
        _cleanup(host)


def test_help_tip_keeps_each_sentence_on_one_line(qapp: QApplication) -> None:
    sentence = "W" * 180
    view = _HelpTipView(f"{sentence}\nshort")
    label = view.contentLabel
    view.show()
    qapp.processEvents()
    assert label.width() >= label.fontMetrics().horizontalAdvance(sentence)
    _assert_unwrapped_lines(label, 2)
    view.close()
    view.deleteLater()
    qapp.processEvents()


def test_help_hint_switches_and_closes_for_outside_press_or_scroll(qapp: QApplication) -> None:
    host = QWidget()
    scroll = QScrollArea(host)
    content = QWidget()
    content_layout = QVBoxLayout(content)
    first = HelpHintButton("config.fields.proxy.help", content)
    second = HelpHintButton("config.fields.users.selected_area.help", content)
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
        _enter(first)
        qapp.processEvents()
        assert len(_visible_tips(host)) == 1
        assert HelpHintButton._owner is first

        _leave(first)
        _enter(second)
        qapp.processEvents()
        visible = _visible_tips(host)
        assert len(visible) == 1
        assert HelpHintButton._owner is second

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


def test_template_source_hint_targets_its_own_row(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(editor_module, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    editor = ConfigEditorWidget()
    editor.resize(960, 650)
    editor.move(40, 100)
    editor.show()
    qapp.processEvents()
    try:
        buttons = {button.help_key: button for button in editor.findChildren(HelpHintButton)}
        source = buttons["config.fields.users._template_source.help"]
        coords = buttons["config.fields.users.template.coords.help"]
        scroll = editor.user_detail_card.findChild(QScrollArea)
        assert scroll is not None
        scroll.ensureWidgetVisible(source)
        qapp.processEvents()
        _enter(source)
        qapp.processEvents()
        tips = _visible_tips(editor)
        assert len(tips) == 1
        tip = tips[0]
        _assert_tip_near_button(tip, source)
        arrow_y = tip.bubble.mapToGlobal(QPoint(0, tip.bubble.height() - 1)).y()
        source_y = source.mapToGlobal(source.rect().center()).y()
        coords_y = coords.mapToGlobal(coords.rect().center()).y()
        assert abs(arrow_y - source_y) < abs(arrow_y - coords_y)
        _click_button_at_position(qapp, source)
        qapp.processEvents()
        assert _visible_tips(editor) == []
    finally:
        _cleanup(editor)


@pytest.mark.parametrize("same_window", [True, False])
def test_config_scroll_dismisses_only_same_window_help(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    same_window: bool,
) -> None:
    monkeypatch.setattr(editor_module, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(editor_module, "TEMPLATES_DIR", tmp_path / "templates")
    editor = ConfigEditorWidget()
    editor.resize(960, 360)
    editor.show()
    scrolling_editor = editor if same_window else ConfigEditorWidget()
    scrolling_editor.resize(960, 360)
    scrolling_editor.show()
    editor.select_globals()
    scrolling_editor.select_globals()
    qapp.processEvents()
    try:
        proxy = next(
            button for button in editor.findChildren(HelpHintButton) if button.help_key == "config.fields.proxy.help"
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
