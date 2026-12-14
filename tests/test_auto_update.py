import os
from collections.abc import Iterator

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from app.gui.update.scheduler import AutoUpdateScheduler


class Checker:
    def __init__(self) -> None:
        self.state = "idle"
        self.checks: list[bool] = []

    def check(self, *, notify_errors: bool) -> None:
        self.checks.append(notify_errors)


@pytest.fixture
def scheduler() -> Iterator[tuple[QApplication, AutoUpdateScheduler, Checker]]:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    checker = Checker()
    scheduler = AutoUpdateScheduler(checker, initial_delay_ms=0)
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
    checker.state = "checking"
    timer.sync(True)
    app.processEvents()
    for checker.state in ("downloading", "ready", "applying", "unsupported", "available"):
        timer.check_if_due()
    assert checker.checks == []

    for checker.state in ("current", "error"):
        timer.check_if_due()
    assert checker.checks == [False, False]
