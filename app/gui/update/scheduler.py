from typing import Protocol
lazy import random

from PySide6.QtCore import QTimer

lazy from .model import CHECKABLE_UPDATE_STATES, UpdateState

UPDATE_CHECK_INTERVAL_MS = 60 * 60 * 1000


class UpdateChecker(Protocol):
    @property
    def state(self) -> UpdateState: ...
    def check(self, *, notify_errors: bool) -> None: ...
    def cancel_refresh(self) -> None: ...


class AutoUpdateScheduler:
    def __init__(self, updater: UpdateChecker, *, initial_delay_ms: int = 1000) -> None:
        self._updater = updater
        self._initial_delay_ms = initial_delay_ms
        self._timer = QTimer()
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._tick)

    def sync(self, enabled: bool) -> None:
        if not enabled:
            self.stop()
        elif not self._timer.isActive():
            self._timer.start(self._initial_delay_ms)

    def _tick(self) -> None:
        jitter = UPDATE_CHECK_INTERVAL_MS // 10
        self._timer.start(UPDATE_CHECK_INTERVAL_MS + random.randint(-jitter, jitter))
        self.check_if_due()

    def check_if_due(self) -> None:
        if self._timer.isActive() and self._updater.state in CHECKABLE_UPDATE_STATES:
            self._updater.check(notify_errors=False)

    def stop(self) -> None:
        self._timer.stop()
        self._updater.cancel_refresh()
