import io
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QByteArray, QPointF, QRectF, Qt
from PySide6.QtGui import QIcon, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from qfluentwidgets import Theme, qconfig

import app.browser.manager as browser_manager
from app.const import assets
from app.gui.about_page import AboutPage
from app.gui.main_window import MainWindow
from app.gui.release_notes.browser import StyledMarkdownBrowser
from app.gui.release_notes.dialog import ReleaseNotesDialog
from app.gui.sticker import COFFEE_STICKER_NAME, PixelStickerWidget, build_coffee_sticker_svg
from app.gui.tool_row import ToolRowWidget
from app.gui.update.model import UpdateSnapshot
from app.log import escape_tag, logger
from app.update.model import PackageManifest, UpdateError
from app.update.service import _copy_bounded, _extract_archive


def _render_svg_image(svg_bytes: bytes) -> QImage:
    renderer = QSvgRenderer(QByteArray(svg_bytes))
    assert renderer.isValid()
    image = QImage(32, 32, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    renderer.render(painter, QRectF(0, 0, 32, 32))
    painter.end()
    return image


def test_coffee_svg_sticker_valid_across_states_themes_and_frames() -> None:
    _app = QApplication.instance() or QApplication([])
    asset_path = assets.stickers / f"{COFFEE_STICKER_NAME}.svg"
    assert asset_path.is_file()
    assert list(assets.stickers.glob("*.svg")) == [asset_path]
    asset_renderer = QSvgRenderer(str(asset_path))
    assert asset_renderer.isValid()
    assert asset_renderer.animated()

    for state in ("stopped", "running", "stopping", "error"):
        for dark in (False, True):
            svg = build_coffee_sticker_svg(state, 0.25, 0.4, dark=dark)
            assert svg.startswith(b"<svg ")
            assert QSvgRenderer(QByteArray(svg)).isValid()

    frame_a = _render_svg_image(build_coffee_sticker_svg("running", 0.0, 0.0, dark=False))
    frame_b = _render_svg_image(build_coffee_sticker_svg("running", 0.35, 0.0, dark=False))
    assert frame_a != frame_b


def test_sticker_widget_visibility_timer_click_boop_and_window_integration() -> None:
    app = QApplication.instance() or QApplication([])
    widget = PixelStickerWidget(size=32)
    assert not widget._timer.isActive()

    widget.show()
    app.processEvents()
    assert widget._timer.isActive()

    boops: list[bool] = []
    widget.booped.connect(lambda: boops.append(True))
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton)
    assert widget._boop == 1.0
    assert boops == [True]
    widget._tick()
    assert 0.0 < widget._boop < 1.0

    widget.hide()
    app.processEvents()
    assert not widget._timer.isActive()
    qconfig.themeChanged.emit(Theme.DARK)
    widget.deleteLater()
    app.processEvents()
    qconfig.themeChanged.emit(Theme.LIGHT)

    noop = lambda *_a, **_k: None  # noqa: E731
    parent_window = MainWindow(
        QIcon(),
        latest_log_sequence=lambda: 0,
        on_start=noop,
        on_stop=noop,
        on_save=noop,
        on_update=noop,
        on_exit=noop,
        on_show_release_notes=noop,
    )
    row = ToolRowWidget(parent_window, noop, noop, noop, noop)
    try:
        row.set_runtime_state("running")
        assert row.sticker.runtime_state == "running"
        parent_window.set_runtime_state("error")
        parent_window.switchTo(parent_window.about_page)
        assert isinstance(parent_window._about_content, AboutPage)
        assert parent_window._about_content.sticker.runtime_state == "error"
    finally:
        row.deleteLater()
        parent_window.allow_exit()
        parent_window.close()
        parent_window.deleteLater()
        app.processEvents()


def test_security_and_pr36_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = QApplication.instance() or QApplication([])

    # 1. Relative Markdown links must never replace the release notes document with local files.
    browser = StyledMarkdownBrowser()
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
    browser.deleteLater()

    # 2. Hidden-to-tray ReleaseNotesHost preserves installed_visible, avoids stacked dialogs, and syncs dismissal.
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
        win.show_release_notes_dialog(version="0.3.1", release_notes="Loading...", installed_mode=True)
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

    # 3. escape_tag preserves odd backslash parity so Loguru colorizer never crashes on `\<tag>`.
    captured: list[str] = []
    sink_id = logger.add(lambda msg: captured.append(str(msg)), colorize=True, format="{message}")
    try:
        logger.opt(colors=True).info(f"Safe: {escape_tag(r'path\<boom>')}")
    finally:
        logger.remove(sink_id)
    assert any("<boom>" in line for line in captured)

    # 4. proxy_settings strips credentials across IPv6, trailing slash, and percent-encoded passwords.
    browser_manager.proxy_settings.cache_clear()
    monkeypatch.setattr(
        browser_manager.GlobalConfig,
        "load",
        lambda: SimpleNamespace(proxy="socks5h://alice:p%40ss%3A1@[::1]:1080/"),
    )
    parsed_proxy = browser_manager.proxy_settings()
    assert parsed_proxy == {"server": "socks5h://[::1]:1080", "username": "alice", "password": "p@ss:1"}
    browser_manager.proxy_settings.cache_clear()

    # 5. Streaming byte budget, NTFS ADS archive member rejection, and case-insensitive Data/Logs protection.
    with pytest.raises(UpdateError, match="expands beyond the allowed size"):
        _copy_bounded(io.BytesIO(b"A" * 4096), io.BytesIO(), written=0, maximum=512)

    ads_archive = tmp_path / "ads.zip"
    with zipfile.ZipFile(ads_archive, "w") as zf:
        zf.writestr("wplace-auto-painter/file.txt:hidden", b"payload")
    with pytest.raises(UpdateError, match="invalid separator"):
        _extract_archive(ads_archive, tmp_path / "out", archive_size=256)

    for forbidden_entry in ("Data", "LOGS", "CON", "trailing."):
        with pytest.raises(ValueError, match="Unsafe managed entry"):
            PackageManifest(
                schema_version=1,
                version="0.3.2",
                tag="v0.3.2",
                commit="a" * 40,
                updater_protocol=1,
                executable="wplace-auto-painter.exe",
                managed_entries=["wplace-auto-painter.exe", forbidden_entry],
            )
