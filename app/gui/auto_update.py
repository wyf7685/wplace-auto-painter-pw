from typing import Protocol

from PySide6.QtCore import QTimer

UPDATE_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000


class UpdateChecker(Protocol):
    @property
    def state(self) -> str: ...
    def check(self, *, notify_errors: bool) -> None: ...


class AutoUpdateScheduler:
    def __init__(self, updater: UpdateChecker, *, initial_delay_ms: int = 1000) -> None:
        self._updater = updater
        self._initial = QTimer()
        self._initial.setSingleShot(True)
        self._initial.setInterval(initial_delay_ms)
        self._initial.timeout.connect(self.check_if_due)
        self._periodic = QTimer()
        self._periodic.setInterval(UPDATE_CHECK_INTERVAL_MS)
        self._periodic.timeout.connect(self.check_if_due)

    def sync(self, enabled: bool) -> None:
        if not enabled:
            self.stop()
        elif not self._periodic.isActive():
            self._initial.start()
            self._periodic.start()

    def check_if_due(self) -> None:
        if self._periodic.isActive() and self._updater.state in {"idle", "current", "error"}:
            self._updater.check(notify_errors=False)

    def stop(self) -> None:
        self._initial.stop()
        self._periodic.stop()
