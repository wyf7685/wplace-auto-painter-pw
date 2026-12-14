import sys
from pathlib import Path
from time import perf_counter
from typing import NoReturn, override
lazy from contextlib import ExitStack

lazy from PySide6 import QtCore, QtGui, QtWidgets
lazy from qfluentwidgets import Theme, setTheme

lazy from app.const import APP_NAME, DATA_DIR, assets
lazy from app.i18n import tr
lazy from app.log import log_archiving, logger
lazy from app.version import get_version_display

lazy from .controller import Controller, GUIStateStore, LogBridge, TaskRuntime
lazy from .update import GuiUpdateController


class Application:
    def __init__(self, ready_file: Path | None, marks: list[tuple[str, float]] | None) -> None:
        (app := QtWidgets.QApplication(sys.argv)).setQuitOnLastWindowClosed(False)
        app.setStyle("Fusion")
        self.app, self._marks, self._ready_file, self._exit_src = app, marks, ready_file, "event_loop"
        self._mark("qt_application")

    def _mark(self, name: str) -> None:
        if self._marks is not None:
            self._marks.append((name, perf_counter()))

    def run(self) -> int:
        lock = QtCore.QLockFile(str(path := DATA_DIR / f".{APP_NAME}.lock"))
        if not lock.tryLock(0):
            QtWidgets.QMessageBox.information(None, APP_NAME, tr("controller.already_running"))
            logger.info("Skipping GUI startup: lock held; lock={!s}, ready={!s}", path, self._ready_file)
            return 0
        setTheme(Theme.AUTO)
        with ExitStack() as st:
            st.callback(lock.unlock)
            st.enter_context(log_archiving())
            updater, bridge, runtime = GuiUpdateController(), LogBridge(), TaskRuntime()
            bridge.start()
            for cb in (lambda: updater.join(timeout=5), bridge.stop, lambda: runtime.join(timeout=10)):
                st.callback(cb)
            state = (store := GUIStateStore(DATA_DIR / "gui_state.json")).load()

            def persist(geo: bool = True) -> None:
                if not (geo and store.load_failed):
                    if geo:
                        ctrl.window.update_state()
                    try:
                        store.save(state)
                    except OSError:
                        logger.exception("Failed to save GUI state; file={!s}", store.path)

            (px := QtGui.QPixmap(16, 16)).fill(QtGui.QColor(0, 120, 215))
            ico = QtGui.QIcon(str(assets.icon)) if assets.icon.is_file() else QtGui.QIcon(px)
            ctrl = Controller(
                icon=ico,
                gui_state=state,
                bridge=bridge,
                runtime=runtime,
                updater=updater,
                tray_available=QtWidgets.QSystemTrayIcon.isSystemTrayAvailable(),
                on_exit=self._quit,
                fetch_installed_notes_on_startup=True,
                on_persist_state=lambda: persist(False),
            )
            self._mark("window_construction")
            self.app.aboutToQuit.connect(persist)
            for cb in (ctrl.close, runtime.stop, lambda: self.app.aboutToQuit.disconnect(persist)):
                st.callback(cb)
            if (marks := self._marks) is not None:

                class _Probe(QtCore.QObject):
                    @override
                    def eventFilter(self, watched: QtCore.QObject, event: QtCore.QEvent) -> bool:
                        if watched is ctrl.window and event.type() == QtCore.QEvent.Type.Paint:
                            marks.append(("first_window_paint", tp := perf_counter()))
                            ctrl.window.removeEventFilter(self)
                            z = zip(marks[1:], marks, strict=False)
                            s = ", ".join(f"{n}={(t - p) * 1e3:.0f}ms" for (n, t), (_, p) in z)
                            msg = f"Startup timing: {s}; python_to_first_paint={(tp - marks[0][1]) * 1e3:.0f}ms"
                            QtCore.QTimer.singleShot(0, lambda: logger.info("{}", msg))
                        return False

                ctrl.window.installEventFilter(_Probe(ctrl.window))
            self._mark("controller_ready")
            logger.opt(colors=True).info("Starting GUI (version=<c>{}</>)", get_version_display())
            ctrl.start()
            self._mark("show_returned")
            if (rf := self._ready_file) is not None:
                QtCore.QTimer.singleShot(0, ctrl.window, lambda: self._mark_ready(rf))
            QtCore.QTimer.singleShot(250, ctrl.window, lambda: updater.cleanup_old_helpers(active_ready_file=rf))
            code = self.app.exec()
        logger.info("GUI exited; exit_code={}, source={}", code, self._exit_src)
        return code

    def _quit(self, source: str, code: int = 0) -> None:
        self._exit_src = source
        self.app.exit(code)

    def _mark_ready(self, rf: Path) -> None:
        try:
            rf.parent.mkdir(parents=True, exist_ok=True)
            rf.write_text("ready\n", encoding="utf-8")
        except OSError:
            logger.exception("Failed to report updated readiness; file={!s}", rf)
            self._quit("update_readiness_failure", 1)


def run_gui(ready_file: Path | None = None, startup_marks: list[tuple[str, float]] | None = None) -> NoReturn:
    try:
        sys.exit(Application(ready_file, startup_marks).run())
    except Exception:
        st = startup_marks[-1][0] if startup_marks else "unknown"
        msg = "Unhandled exception in GUI; version={}, platform={}, ready={!s}, stage={}"
        logger.opt(exception=True).critical(msg, get_version_display(), sys.platform, ready_file, st)
        sys.exit(1)
