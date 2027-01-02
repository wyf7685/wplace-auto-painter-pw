import sys
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter
from typing import NoReturn, override
lazy from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject
lazy from PySide6.QtCore import QEvent, QLockFile, QTimer
lazy from PySide6.QtGui import QColor, QIcon, QPixmap
lazy from PySide6.QtWidgets import QApplication, QSystemTrayIcon

lazy from app import assets
lazy from app.bootstrap import initialize_runtime
lazy from app.config import ThemeMode, write_atomic_bytes
lazy from app.const import APP_NAME, DATA_DIR
lazy from app.i18n import lang, tr
lazy from app.log import log_archiving, logger
lazy from app.version import get_version_display

lazy from .controller import Controller
lazy from .logging import LogBridge
lazy from .runtime import TaskRuntime
lazy from .shell import MainWindow
lazy from .state import GUIState, GUIStateStore
lazy from .theme import apply_configured_theme, apply_theme
lazy from .update import AutoUpdateScheduler, GuiUpdateController, ReleaseNotesCache
lazy from .widgets import show_info_dialog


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
    if assets.ICON.is_file():
        return QIcon(str(assets.ICON))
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

    @staticmethod
    def _lock_failed(error: QLockFile.LockError) -> int:
        # A rejected instance must not load the owner's configuration, even for the dialog.
        lang.set_language(None)
        apply_theme(ThemeMode.AUTO)
        if error == QLockFile.LockError.LockFailedError:
            show_info_dialog(None, APP_NAME, tr("controller.already_running"))
            return 0
        if error == QLockFile.LockError.PermissionError:
            message = tr("controller.lock_permission", path=str(DATA_DIR))
        else:
            message = tr("controller.lock_failed", path=str(DATA_DIR))
        show_info_dialog(None, APP_NAME, message)
        return 1

    def run(self) -> int:
        try:
            DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        except PermissionError:
            return self._lock_failed(QLockFile.LockError.PermissionError)
        except OSError:
            return self._lock_failed(QLockFile.LockError.UnknownError)
        lock = QLockFile(str(DATA_DIR / f".{APP_NAME}.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            return self._lock_failed(lock.error())
        try:
            initialize_runtime(self._marks)
            with log_archiving():
                exit_code = self._run_gui()
        finally:
            lock.unlock()
        logger.info("GUI exited; exit_code={}, source={}", exit_code, self._exit_source)
        return exit_code

    def _run_gui(self) -> int:
        apply_configured_theme()
        with ExitStack() as resources:
            updater = GuiUpdateController()
            controller = self._assemble(resources, updater)
            if self._marks is not None:
                paint_filter = _StartupPaintFilter(controller.window, self._marks)
                controller.window.installEventFilter(paint_filter)
            self._mark("controller_ready")
            logger.opt(colors=True).info("Starting GUI (version=<c>{}</>)", get_version_display())
            controller.start()
            self._mark("show_returned")
            if self._ready_file is not None:
                QTimer.singleShot(0, controller.window, self._mark_update_ready)
            QTimer.singleShot(250, controller.window, updater.cleanup_old_helpers)
            return self.app.exec()

    def _assemble(self, resources: ExitStack, updater: GuiUpdateController) -> Controller:
        bridge = LogBridge()
        bridge.start()
        resources.callback(bridge.stop)
        resources.callback(updater.close)
        runtime = TaskRuntime()

        store = GUIStateStore(DATA_DIR / "gui_state.json")
        state = store.load()

        writer = resources.enter_context(ThreadPoolExecutor(max_workers=1, thread_name_prefix="gui-state"))

        def save_snapshot(snapshot: GUIState) -> None:
            try:
                store.save(snapshot)
            except OSError:
                logger.exception("Failed to save GUI state; state_file={!s}", store.path)

        def persist_state() -> None:
            # Never share mutable window/cache models with the writer. The exit stack drains writes in order.
            writer.submit(save_snapshot, state.model_copy(deep=True))

        controller = Controller(
            icon=_load_icon(),
            window_state=state.main_window,
            notes_cache=ReleaseNotesCache(state, on_persist=persist_state),
            bridge=bridge,
            runtime=runtime,
            updater=updater,
            scheduler=AutoUpdateScheduler(updater),
            tray_available=QSystemTrayIcon.isSystemTrayAvailable(),
            on_exit=self._quit,
        )
        # Join worker threads before releasing the single-instance data/ lock in run().
        resources.callback(controller.close)
        resources.callback(runtime.join)
        resources.callback(runtime.stop)
        self._mark("window_construction")

        def save_gui_state_on_quit() -> None:
            controller.window.update_state()
            persist_state()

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
            # Older helpers accept the mere presence of this path as a successful startup.
            write_atomic_bytes(ready_file, b"ready\n")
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
