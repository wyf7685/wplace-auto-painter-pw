import os
from collections.abc import Iterator

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from app.gui.update.model import UpdateState
from app.gui.update.scheduler import AutoUpdateScheduler


class Checker:
    def __init__(self) -> None:
        self.state = UpdateState.IDLE
        self.checks: list[bool] = []
        self.cancelled = False

    def check(self, *, notify_errors: bool) -> None:
        self.checks.append(notify_errors)

    def cancel_refresh(self) -> None:
        self.cancelled = True


@pytest.fixture
def scheduler(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[QApplication, AutoUpdateScheduler, Checker]]:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    checker = Checker()
    monkeypatch.setattr("app.gui.update.scheduler._INITIAL_DELAY_MS", 0)
    scheduler = AutoUpdateScheduler(checker)
    try:
        yield app, scheduler, checker
    finally:
        scheduler.stop()


def test_only_enabling_schedules_an_initial_check(scheduler: tuple[QApplication, AutoUpdateScheduler, Checker]) -> None:
    app, timer, checker = scheduler
    timer.sync(True)
    timer.sync(False)
    app.processEvents()
    timer.check_if_due()
    assert checker.checks == []

    timer.sync(True)
    app.processEvents()
    assert checker.checks == [False]
    timer.sync(True)
    app.processEvents()
    assert checker.checks == [False]

    timer.sync(False)
    timer.sync(True)
    app.processEvents()
    assert checker.checks == [False, False]


def test_periodic_checks_skip_busy_updater(scheduler: tuple[QApplication, AutoUpdateScheduler, Checker]) -> None:
    app, timer, checker = scheduler
    checker.state = UpdateState.CHECKING
    timer.sync(True)
    app.processEvents()
    for checker.state in (UpdateState.DOWNLOADING, UpdateState.READY, UpdateState.APPLYING, UpdateState.UNSUPPORTED):
        timer.check_if_due()
    assert checker.checks == []

    for checker.state in (UpdateState.CURRENT, UpdateState.ERROR, UpdateState.AVAILABLE):
        timer.check_if_due()
    assert checker.checks == [False, False, False]
    timer.stop()
    assert checker.cancelled


def test_each_tick_reschedules_with_fresh_jitter(
    scheduler: tuple[QApplication, AutoUpdateScheduler, Checker], monkeypatch: pytest.MonkeyPatch
) -> None:
    app, timer, checker = scheduler
    monkeypatch.setattr("random.randint", lambda low, high: low if not checker.checks else high)
    timer.sync(True)
    app.processEvents()
    assert timer._timer.interval() == 54 * 60_000
    timer._timer.timeout.emit()
    assert timer._timer.interval() == 66 * 60_000
    assert checker.checks == [False, False]
