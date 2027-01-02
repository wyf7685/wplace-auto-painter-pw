import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
from qfluentwidgets import Theme, qconfig, setTheme

from app.gui.progress import page as view
from app.gui.progress.estimates import UNKNOWN, countdown, estimate
from app.gui.progress.model import AccountStatus
from app.gui.progress.page import PaintStatusPage, _Field
from app.i18n import lang, tr
from app.schemas.wplace import Charges
lazy from app.wplace.progress import (
    AccountObservation,
    PaintOperation,
    PaintPhase,
    PaintResources,
    PaintSessionStats,
    PaintSnapshot,
    WaitReason,
)

_NOW = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)


def resources(
    count: float = 20.25, cooldown: int = 2000, *, pending: bool = False, droplets: int = 37
) -> PaintResources:
    return PaintResources(
        observation=AccountObservation(
            id=123,
            name="Sample",
            level=4.25,
            pixels_painted=1220,
            droplets=droplets,
            observed_at=_NOW,
            charges=Charges.model_validate({"count": count, "max": 100, "cooldownMs": cooldown}),
        ),
        pending=pending,
    )


def local(seconds: int) -> str:
    return (_NOW + timedelta(seconds=seconds)).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def test_fractional_estimate_uses_observation_time_not_monotonic_deadline() -> None:
    saved = resources()
    assert estimate(saved, 30, _NOW - timedelta(days=1)) == ("20.25", local(20), local(160))
    assert estimate(saved, 30, _NOW + timedelta(seconds=1)) == ("20.75", local(20), local(160))
    assert estimate(saved, 30, _NOW + timedelta(seconds=19.5)) == ("30", tr("progress.reached"), local(160))
    assert estimate(saved, None, _NOW + timedelta(days=2)) == ("100", UNKNOWN, tr("progress.reached"))
    assert saved.observation.charges.count == 20.25


def test_above_capacity_zero_cooldown_and_unknown_resources() -> None:
    reached, impossible = tr("progress.reached"), tr("progress.unreachable")
    assert estimate(resources(120.5, 0), 120, _NOW) == ("120.5", reached, reached)
    assert estimate(resources(120.5), 121, _NOW + timedelta(days=1)) == ("120.5", impossible, reached)
    assert estimate(resources(100), 101, _NOW) == ("100", impossible, reached)
    assert estimate(resources(10, 0), 11, _NOW) == (UNKNOWN, UNKNOWN, UNKNOWN)
    assert estimate(resources(10, 0), 9, _NOW) == (UNKNOWN, reached, UNKNOWN)
    assert estimate(resources(10, 0), 110, _NOW) == (UNKNOWN, impossible, UNKNOWN)
    assert estimate(resources(120, pending=True), 50, _NOW) == (UNKNOWN, UNKNOWN, UNKNOWN)
    assert estimate(None, 50, _NOW) == (UNKNOWN, UNKNOWN, UNKNOWN)
    assert countdown(None, 0) == UNKNOWN
    assert countdown(10.01, 10) == "00:00:01"
    assert countdown(0, 1) == "00:00:00"
    assert countdown(90062, 1) == "25:01:01"


@pytest.fixture
def page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[PaintStatusPage]:
    monkeypatch.chdir(tmp_path)
    app = QApplication.instance() or QApplication([])
    previous = lang.get_language()
    lang.set_language("en_US")
    parent = QWidget()
    layout = QVBoxLayout(parent)
    widget = PaintStatusPage(parent)
    layout.addWidget(widget)
    parent.resize(980, 660)
    parent.show()
    app.processEvents()
    try:
        yield widget
    finally:
        parent.close()
        parent.deleteLater()
        app.processEvents()
        lang.set_language(previous)


def value(page: PaintStatusPage, field: _Field) -> str:
    return page._fields[field].value.accessibleName()


def test_read_only_unsaved_accounts_do_not_imply_measurements_or_runs(page: PaintStatusPage) -> None:
    assert page._empty.isVisible()
    page.set_accounts([AccountStatus("first", "duplicate", 50), AccountStatus("second", "duplicate", None)])
    assert value(page, _Field.MEASURED) == UNKNOWN
    assert value(page, _Field.PIXELS) == UNKNOWN
    assert "50" in page._fields[_Field.MINIMUM].caption.accessibleName()
    page._table.setFocus()
    QTest.keyClick(page._table, Qt.Key.Key_Down)
    assert page._fields[_Field.MINIMUM].caption.accessibleName() == tr("progress.field.minimum")
    QTest.keyClick(page._table, Qt.Key.Key_F2)
    QTest.keyClicks(page._table, "changed")
    assert page._cell(1, 0).text() == "duplicate"
    page.set_accounts([AccountStatus("second", "renamed", None), AccountStatus("first", "duplicate", 50)])
    assert page._table.currentRow() == 0
    assert page._title.accessibleName() == "renamed"
    page.set_accounts([AccountStatus("first", "duplicate", 50)])
    assert page._title.accessibleName() == "duplicate"
    page.set_accounts([AccountStatus("first", "renamed", 25), AccountStatus("second", "duplicate", 50)], reloaded=True)
    assert page._title.accessibleName() == "duplicate"
    assert page._table.currentRow() == 1


def test_hidden_minimized_and_stopped_do_not_advance_schedule(
    page: PaintStatusPage, monkeypatch: pytest.MonkeyPatch
) -> None:
    seconds = 0

    class Clock:
        @staticmethod
        def now(_zone: object) -> datetime:
            return _NOW + timedelta(seconds=seconds)

    monkeypatch.setattr(view, "datetime", Clock)
    monkeypatch.setattr(view, "monotonic", lambda: 40 + seconds)
    waiting = PaintSnapshot(
        identifier="one", minimum=30, phase=PaintPhase.WAITING, reason=WaitReason.RETRY, deadline=50.1
    )
    account = AccountStatus("1", "one", 30, waiting, resources(), historical=True)
    page.set_accounts([account])
    assert page._timer.isActive()
    assert value(page, _Field.ACTION) == tr(WaitReason.RETRY.tr_key())
    assert value(page, _Field.NEXT) == "00:00:11"
    assert value(page, _Field.MINIMUM) == local(20)
    assert value(page, _Field.FULL) == local(160)
    page.hide()
    assert not page._timer.isActive()
    seconds = 3
    page.show()
    assert value(page, _Field.NEXT) == "00:00:08"
    assert value(page, _Field.ESTIMATE) == "21.75"
    page.window().showMinimized()
    QApplication.processEvents()
    assert not page._timer.isActive()
    seconds = 20
    page.window().showNormal()
    QApplication.processEvents()
    assert page._timer.isActive()
    assert value(page, _Field.NEXT) == "00:00:00"
    assert value(page, _Field.MINIMUM) == tr("progress.reached")
    assert page._phase.label.text() == tr("progress.phase.waiting")
    page.update_account(
        replace(account, snapshot=PaintSnapshot(identifier="one", minimum=30, phase=PaintPhase.STOPPED))
    )
    seconds = 30
    page._timer.timeout.emit()
    assert value(page, _Field.NEXT) == page._cell(0, 5).text() == UNKNOWN
    assert value(page, _Field.ESTIMATE) == "35.25"


def test_selection_by_key_summary_and_pending_survive_updates(page: PaintStatusPage) -> None:
    stats = PaintSessionStats(batches=2, pixels=56, last_pixels=30, last_at=_NOW, purchases=3, retries=2)
    running = PaintSnapshot(
        identifier="one", minimum=50, phase=PaintPhase.RUNNING, operation=PaintOperation.PAINT, stats=stats
    )
    one = AccountStatus("a", "one", 50, running)
    two = AccountStatus(
        "b",
        "two",
        20,
        PaintSnapshot(identifier="two", minimum=20, phase=PaintPhase.QUEUED),
        resources(pending=True),
        True,
    )
    page.set_accounts([one, two])
    page.setFocus()
    QApplication.processEvents()
    assert page._table.hasFocus()
    assert page._cell(0, 1).text() == tr("progress.operation.paint")
    assert value(page, _Field.LAST_PIXELS) == "30"
    assert value(page, _Field.LAST_AT) == local(0)
    assert value(page, _Field.PURCHASES) == "3"
    assert value(page, _Field.RETRIES) == "2"
    assert [metric.value.text() for metric in page._totals] == ["2", "1", "1", "0", "56"]
    QTest.keyClick(page._table, Qt.Key.Key_Down)
    assert page._phase.label.text() == tr("progress.phase.queued")
    assert tr("progress.historical_pending") in page._cell(1, 2).text()
    assert value(page, _Field.MEASURED) == "20.25 / 100"
    assert value(page, _Field.OBSERVED) == local(0)
    assert value(page, _Field.ESTIMATE) == UNKNOWN
    lang.set_language("zh_CN")
    page.retranslate()
    assert page._table.currentRow() == 1
    assert page._phase.label.text() == "等待启动"
    assert page._cell(1, 2).text().startswith("历史 · 待刷新")
    assert value(page, _Field.ESTIMATE) == UNKNOWN
    assert value(page, _Field.MINIMUM) == UNKNOWN
    assert value(page, _Field.FULL) == UNKNOWN
    failed = replace(one, snapshot=PaintSnapshot(identifier="one", minimum=50, phase=PaintPhase.FAILED, stats=stats))
    page.update_account(failed)
    assert [metric.value.text() for metric in page._totals] == ["2", "0", "1", "1", "56"]
    assert value(page, _Field.MEASURED) == "20.25 / 100"
    page.set_accounts([replace(two, identifier="renamed"), failed])
    assert page._table.currentRow() == 0
    assert "renamed" in page._title.text()
    page.update_account(replace(two, resources=resources(101), historical=False))
    assert value(page, _Field.ESTIMATE) == "101"
    assert page._cell(0, 2).text() == "101 / 100"
    finished = PaintSnapshot(identifier="two", minimum=20, phase=PaintPhase.FINISHED, stats=stats)
    page.update_account(replace(two, snapshot=finished, resources=resources(101), historical=False))
    assert page._phase.label.text() == "本次结束"
    assert value(page, _Field.NEXT) == UNKNOWN
    assert value(page, _Field.BATCHES) == "2"
    assert page._totals[-1].value.text() == "112"
    page.set_accounts([])
    assert page._empty.isVisible()
    assert not page._details.isVisible()
    assert not page._timer.isActive()


def test_theme_language_long_text_and_narrow_layout(page: PaintStatusPage) -> None:
    name = "<b>Example</b>" * 100
    page.set_accounts([AccountStatus("a", name, None, resources=resources(120), historical=True)])
    previous = qconfig.themeMode.value
    try:
        page.window().resize(480, 400)
        for language, theme in (("lzh", Theme.DARK), ("zh_CN", Theme.LIGHT), ("en_US", Theme.DARK)):
            lang.set_language(language)
            page.retranslate()
            setTheme(theme, save=False)
            QApplication.processEvents()
            assert page.width() <= 480
            assert page._table.horizontalScrollBar().maximum() > 0
            assert page._scroll.verticalScrollBar().maximum() > 0
            assert page._cell(0, 0).text() == name
            assert page._title.text().endswith("…")
            assert page._title.accessibleName().startswith(name)
            assert page._identity.text() == "Sample · #123"
            assert tr("progress.historical") in page._cell(0, 2).text()
            assert page._freshness.isVisible()
            assert page._freshness.label.text() == tr("progress.historical")
            assert page._freshness.toolTip() == tr("progress.historical_hint")
            assert page._fields[_Field.MEASURED].caption.accessibleName() == tr("progress.field.measured")
            assert page._phase.label.text() == tr("progress.idle")
            assert value(page, _Field.ESTIMATE) == "120"
            assert value(page, _Field.MINIMUM) == UNKNOWN
            assert value(page, _Field.PIXELS) == UNKNOWN
    finally:
        setTheme(previous, save=False)


def test_header_width_zero_summary_tones_and_action_shortcuts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    app = QApplication.instance() or QApplication([])
    previous = lang.get_language()
    lang.set_language("en_US")
    opened: list[str] = []
    parent = QWidget()
    layout = QVBoxLayout(parent)
    widget = PaintStatusPage(
        parent,
        on_open_config=lambda: opened.append("config"),
        on_open_logs=lambda: opened.append("logs"),
    )
    layout.addWidget(widget)
    parent.resize(980, 660)
    parent.show()
    app.processEvents()
    try:
        assert widget._open_config_btn.isVisible()
        widget._open_config_btn.click()
        assert opened == ["config"]
        # Zero counters stay muted rather than displaying red/amber/blue zeros.
        for metric in widget._totals[1:4]:
            assert "#ff57606a" in metric.value.styleSheet().lower() or "#ff9ca3af" in metric.value.styleSheet().lower()

        long_name = "never-run-account-with-a-fairly-long-identifier-string-here"
        failed = AccountStatus(
            "f",
            "failed-one",
            20,
            PaintSnapshot(identifier="failed-one", minimum=20, phase=PaintPhase.FAILED),
            resources(pending=True),
            False,
        )
        queued = AccountStatus(
            "q",
            long_name,
            50,
            PaintSnapshot(identifier=long_name, minimum=50, phase=PaintPhase.QUEUED),
            None,
            False,
        )
        widget.set_accounts([queued, failed])
        app.processEvents()
        # Hidden identity must not reserve half the header width against a long account title.
        assert not widget._identity.isVisible()
        assert widget._title.text() == long_name
        assert widget._phase._tone == "warning"
        assert not widget._logs_btn.isVisible()
        assert (
            "#ff912018" in widget._totals[3].value.styleSheet().lower()
            or "#fffecdd3" in widget._totals[3].value.styleSheet().lower()
        )

        widget._table.setCurrentCell(1, 0)
        app.processEvents()
        assert widget._logs_btn.isVisible()
        assert widget._freshness.isVisible()
        assert widget._freshness.toolTip() == tr("progress.pending_hint")
        widget._logs_btn.click()
        assert opened == ["config", "logs"]
    finally:
        parent.close()
        parent.deleteLater()
        app.processEvents()
        lang.set_language(previous)


def test_sorting_ctrl_click_scroll_reset_and_truncation_tooltips(page: PaintStatusPage) -> None:
    running = AccountStatus(
        "a",
        "alpha",
        20,
        PaintSnapshot(identifier="alpha", minimum=20, phase=PaintPhase.RUNNING, operation=PaintOperation.VERIFY),
        resources(10),
        False,
    )
    failed = AccountStatus(
        "b",
        "beta-with-a-very-long-account-identifier-that-will-definitely-overflow",
        20,
        PaintSnapshot(
            identifier="beta-with-a-very-long-account-identifier-that-will-definitely-overflow",
            minimum=20,
            phase=PaintPhase.FAILED,
        ),
        resources(90),
        False,
    )
    idle = AccountStatus("c", "gamma", 20, None, None, False)
    page.set_accounts([running, failed, idle])
    QApplication.processEvents()

    # Short cells must not show redundant tooltips; truncated cells do.
    assert page._cell(0, 0).toolTip() == ""
    assert page._cell(1, 0).toolTip().startswith("<qt>beta-with-a-very-long")

    # Ctrl+Click on the selected row must keep visual selection synchronized with the details panel.
    index = page._table.model().index(0, 0)
    rect = page._table.visualRect(index)
    QTest.mouseClick(
        page._table.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, rect.center()
    )
    QApplication.processEvents()
    assert page._table.currentRow() == 0
    assert [idx.row() for idx in page._table.selectionModel().selectedRows()] == [0]

    # Sorting by Action / reason places Failed before Running and keeps selection on alpha; third click restores order.
    page._toggle_sort(1)
    assert [a.key for a in page._accounts] == ["b", "a", "c"]
    current = page._current()
    assert current is not None
    assert current.key == "a"
    page._toggle_sort(1)
    assert [a.key for a in page._accounts] == ["c", "a", "b"]
    page._toggle_sort(1)
    assert [a.key for a in page._accounts] == ["a", "b", "c"]

    # Sorting numeric column keeps missing observations at the bottom in both directions.
    page._toggle_sort(2)
    assert [a.key for a in page._accounts] == ["a", "b", "c"]
    page._toggle_sort(2)
    assert [a.key for a in page._accounts] == ["b", "a", "c"]

    # Manual column width resize is respected on subsequent window resizes and updates tooltips.
    page._table.setColumnWidth(1, 60)
    QApplication.processEvents()
    assert page._user_resized_columns
    assert page._cell(1, 1).toolTip() == f"<qt>{tr('progress.operation.verify')}</qt>"
    page.window().resize(1040, 660)
    QApplication.processEvents()
    assert page._table.columnWidth(1) == 60

    # Switching accounts resets the details scroll bar to the top.
    page.window().resize(520, 420)
    QApplication.processEvents()
    sb = page._scroll.verticalScrollBar()
    assert sb.maximum() > 0
    sb.setValue(sb.maximum())
    page._table.setCurrentCell(0, 0)
    QApplication.processEvents()
    assert sb.value() == 0


@pytest.mark.parametrize("column", [2, 3, 4, 5], ids=["balance", "droplets", "pixels", "countdown"])
def test_live_sort_moves_changed_rows_and_keeps_selection(
    page: PaintStatusPage, monkeypatch: pytest.MonkeyPatch, column: int
) -> None:
    monkeypatch.setattr(view, "monotonic", lambda: 100.0)

    def account(name: str, n: int) -> AccountStatus:
        snapshot = PaintSnapshot(
            identifier=name,
            minimum=20,
            phase=PaintPhase.WAITING,
            reason=WaitReason.INTERVAL,
            deadline=100 + n if column == 5 else 120,
            stats=PaintSessionStats(pixels=n if column == 4 else 0),
        )
        measured = resources(n if column == 2 else 20, droplets=n if column == 3 else 37)
        return AccountStatus(name, name, 20, snapshot, measured)

    def names() -> list[str]:
        return [page._cell(row, 0).text() for row in range(3)]

    idle = AccountStatus("gamma", "gamma", 20)
    page.set_accounts([account("alpha", 10), account("beta", 30), idle])
    page._toggle_sort(column)
    page.update_account(account("alpha", 80))
    assert names() == ["beta", "alpha", "gamma"]
    assert page._table.currentRow() == 1
    assert page._title.accessibleName() == "alpha"
    field = {2: _Field.MEASURED, 3: _Field.DROPLETS, 4: _Field.PIXELS, 5: _Field.NEXT}[column]
    assert value(page, field) == page._cell(1, column).text()

    page._toggle_sort(column)
    page.update_account(account("gamma", 90))
    assert names() == ["gamma", "alpha", "beta"]
    assert page._table.currentRow() == 1
    page.update_account(idle)
    assert names() == ["alpha", "beta", "gamma"]
    page.update_account(account("beta", 95))
    assert names() == ["beta", "alpha", "gamma"]
    latest = page._cell(0, column).text()
    page.update_account(account("alpha", 95))
    assert names() == ["alpha", "beta", "gamma"]
    page._toggle_sort(column)
    assert names() == ["alpha", "beta", "gamma"]
    assert page._cell(0, column).text() == page._cell(1, column).text() == latest


def test_action_sort_follows_language_and_live_phase(page: PaintStatusPage) -> None:
    opening = PaintSnapshot(
        identifier="alpha", minimum=20, phase=PaintPhase.RUNNING, operation=PaintOperation.OPEN_BROWSER
    )
    verifying = PaintSnapshot(identifier="beta", minimum=20, phase=PaintPhase.RUNNING, operation=PaintOperation.VERIFY)
    page.set_accounts([AccountStatus("a", "alpha", 20, opening), AccountStatus("b", "beta", 20, verifying)])
    QApplication.processEvents()
    header = page._table.horizontalHeader()
    point = header.viewport().rect().center()
    point.setX(header.sectionViewportPosition(1) + header.sectionSize(1) // 2)
    QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert page._cell(0, 0).text() == "beta"
    assert page._table.currentRow() == 1

    lang.set_language("zh_CN")
    page.retranslate()
    assert page._cell(0, 0).text() == "alpha"
    assert page._cell(0, 1).text() == tr("progress.operation.open_browser")
    assert page._table.currentRow() == 0
    failed = PaintSnapshot(identifier="beta", minimum=20, phase=PaintPhase.FAILED)
    page.update_account(AccountStatus("b", "beta", 20, failed))
    assert page._cell(0, 0).text() == "beta"
    assert page._table.currentRow() == 1
    assert page._title.accessibleName() == "alpha"
    assert value(page, _Field.ACTION) == tr("progress.operation.open_browser")


@pytest.mark.parametrize("reloaded", [False, True], ids=["delete", "reload"])
def test_details_scroll_follows_account_identity(page: PaintStatusPage, reloaded: bool) -> None:
    alpha = AccountStatus("1", "alpha", 20, resources=resources(10))
    beta = AccountStatus("2", "beta", 20, resources=resources(30))
    page.set_accounts([alpha, beta])
    page.window().resize(520, 420)
    QApplication.processEvents()
    bar = page._scroll.verticalScrollBar()
    position = bar.maximum() // 2
    assert position > 0
    bar.setValue(position)
    page._toggle_sort(2)
    page.update_account(replace(alpha, resources=resources(80)))
    QApplication.processEvents()
    assert page._table.currentRow() == 1
    assert [index.row() for index in page._table.selectionModel().selectedRows()] == [1]
    assert bar.value() == position

    if reloaded:
        # The loader reassigns keys by position, even when the selected name survives.
        page.set_accounts([replace(beta, key="1"), replace(alpha, key="2")], reloaded=True)
        assert page._title.accessibleName() == "alpha"
        assert bar.value() == position
        page.set_accounts([replace(beta, key="1")], reloaded=True)
    else:
        page.set_accounts([beta])
    QApplication.processEvents()
    assert page._table.currentRow() == 0
    assert page._title.accessibleName() == "beta"
    assert bar.value() == 0
