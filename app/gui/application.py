import sys
from pathlib import Path
from time import perf_counter
from typing import NoReturn, override
lazy from contextlib import ExitStack

from PySide6.QtCore import QObject
lazy from PySide6.QtCore import QEvent, QLockFile, QTimer
lazy from PySide6.QtGui import QColor, QIcon, QPixmap
lazy from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon
lazy from qfluentwidgets import Theme, setTheme

lazy from app.const import APP_NAME, DATA_DIR, assets
lazy from app.i18n import tr
lazy from app.log import logger
lazy from app.log_archive import log_archiving
lazy from app.version import get_version_display

lazy from .controller import Controller
lazy from .logging import LogBridge
lazy from .main_window import MainWindow
lazy from .runtime import TaskRuntime
lazy from .state import GUIStateStore
lazy from .update import AutoUpdateScheduler, GuiUpdateController


class _StartupPaintFilter(QObject):
    def __init__(self, window: MainWindow, marks: list[tuple[str, float]]) -> None:
        super().__init__(window)
        self.window = window
        self.marks = marks

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.window and event.type() == QEvent.Type.Paint:
            self.marks.append(("first_window_paint", perf_counter()))
            self.window.removeEventFilter(self)
            QTimer.singleShot(0, self._report)
        return False

    def _report(self) -> None:
        first = self.marks[0][1]
        stages = ", ".join(
            f"{name}={(timestamp - previous) * 1000:.0f}ms"
            for (name, timestamp), (_, previous) in zip(self.marks[1:], self.marks, strict=False)
        )
        painted_at = next(timestamp for name, timestamp in self.marks if name == "first_window_paint")
        logger.info(f"Startup timing: {stages}; python_to_first_paint={(painted_at - first) * 1000:.0f}ms")


def _load_icon() -> QIcon:
    if assets.icon.is_file():
        return QIcon(str(assets.icon))
    pixmap = QPixmap(16, 16)
    pixmap.fill(QColor(0, 120, 215))
    return QIcon(pixmap)


class Application:
    def __init__(self, ready_file: Path | None, startup_marks: list[tuple[str, float]] | None) -> None:
        self.app = QApplication(sys.argv)
        self.app.setQuitOnLastWindowClosed(False)
        self.app.setStyle("Fusion")
        self._marks = startup_marks
        self._mark("qt_application")
        self._ready_file = ready_file
        self._exit_source = "event_loop"

    def _mark(self, name: str) -> None:
        if self._marks is not None:
            self._marks.append((name, perf_counter()))

    def run(self) -> int:
        path = DATA_DIR / f".{APP_NAME}.lock"
        lock = QLockFile(str(path))
        if not lock.tryLock(0):
            QMessageBox.information(None, APP_NAME, tr("controller.already_running"))
            logger.info(
                "Skipping GUI startup because another instance holds the application lock; "
                "lock_file={!s}, ready_file={!s}",
                path,
                self._ready_file,
            )
            return 0
        try:
            with log_archiving():
                exit_code = self._run_gui()
        finally:
            lock.unlock()
        logger.info("GUI exited; exit_code={}, source={}", exit_code, self._exit_source)
        return exit_code

    def _run_gui(self) -> int:
        setTheme(Theme.AUTO)
        with ExitStack() as resources:
            updater = GuiUpdateController()
            resources.callback(updater.join, timeout=5)
            controller = self._assemble(resources, updater)
            if self._marks is not None:
                paint_filter = _StartupPaintFilter(controller.window, self._marks)
                controller.window.installEventFilter(paint_filter)
            self._mark("controller_ready")
            logger.opt(colors=True).info("Starting GUI (version=<c>{}</>)", get_version_display())
            controller.start()
            self._mark("show_returned")
            ready_file = self._ready_file
            if ready_file is not None:
                QTimer.singleShot(0, controller.window, self._mark_update_ready)
            QTimer.singleShot(
                250,
                controller.window,
                lambda: updater.cleanup_old_helpers(active_ready_file=ready_file),
            )
            return self.app.exec()

    def _assemble(self, resources: ExitStack, updater: GuiUpdateController) -> Controller:
        bridge = LogBridge()
        bridge.start()
        resources.callback(bridge.stop)
        runtime = TaskRuntime()
        resources.callback(runtime.join, timeout=10)

        store = GUIStateStore(DATA_DIR / "gui_state.json")
        state = store.load()

        def persist_state(*, include_geometry: bool = False) -> None:
            if include_geometry and store.load_failed:
                # Do not overwrite an unreadable gui_state.json solely to flush window geometry on exit.
                return
            if include_geometry:
                controller.window.update_state()
            try:
                store.save(state)
            except OSError:
                logger.exception("Failed to save GUI state; state_file={!s}", store.path)

        controller = Controller(
            icon=_load_icon(),
            gui_state=state,
            bridge=bridge,
            runtime=runtime,
            updater=updater,
            scheduler=AutoUpdateScheduler(updater),
            tray_available=QSystemTrayIcon.isSystemTrayAvailable(),
            on_exit=self._quit,
            fetch_installed_notes_on_startup=True,
            on_persist_state=persist_state,
        )
        # Join worker threads before releasing the single-instance data/ lock in run().
        resources.callback(controller.close)
        resources.callback(runtime.stop)
        self._mark("window_construction")

        def save_gui_state_on_quit() -> None:
            persist_state(include_geometry=True)

        self.app.aboutToQuit.connect(save_gui_state_on_quit)
        resources.callback(self.app.aboutToQuit.disconnect, save_gui_state_on_quit)
        return controller

    def _quit(self, source: str) -> None:
        self._exit_source = source
        self.app.quit()

    def _mark_update_ready(self) -> None:
        ready_file = self._ready_file
        if ready_file is None:
            return
        try:
            ready_file.parent.mkdir(parents=True, exist_ok=True)
            ready_file.write_text("ready\n", encoding="utf-8")
        except OSError:
            logger.exception(
                "Failed to report updated application readiness; ready_file={!s}, app_version={}; exiting with code 1",
                ready_file,
                get_version_display(),
            )
            self._exit_source = "update_readiness_failure"
            self.app.exit(1)


def run_gui(ready_file: Path | None = None, startup_marks: list[tuple[str, float]] | None = None) -> NoReturn:
    try:
        exit_code = Application(ready_file, startup_marks).run()
    except Exception:
        logger.opt(exception=True).critical(
            "Unhandled exception in GUI; app_version={}, platform={}, ready_file={!s}, startup_stage={}; "
            "exiting with code 1",
            get_version_display(),
            sys.platform,
            ready_file,
            startup_marks[-1][0] if startup_marks else "unknown",
        )
        exit_code = 1
    sys.exit(exit_code)
