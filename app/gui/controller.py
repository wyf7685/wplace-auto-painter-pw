import threading
from collections.abc import Callable
from functools import partialmethod
from typing import Any, Literal, NamedTuple
lazy from collections import deque
lazy from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from PySide6.QtCore import QObject, Qt, Signal, Slot
lazy import anyio
lazy import loguru
lazy from PySide6.QtGui import QIcon
lazy from PySide6.QtWidgets import QMessageBox, QSystemTrayIcon
lazy from qfluentwidgets import InfoBar, InfoBarPosition

from app.exception import ConfigError
lazy from app.config import GlobalConfig, write_document
lazy from app.const import APP_NAME, GLOBAL_CONFIG_FILE
lazy from app.i18n import tr
lazy from app.log import log_format, logger
lazy from app.wplace import run_painter

lazy from .config import SaveResult
lazy from .main_window import AppTrayIcon, MainWindow
lazy from .update import AutoUpdateScheduler, GuiUpdateController, UpdateCoordinator

type RuntimeState = Literal["stopped", "running", "stopping", "error"]
type Confirmation = Literal["save", "discard", "cancel"]
type Action = Literal["start", "save", "exit", "update"]


def runtime_active(state: RuntimeState) -> bool:
    return state in {"running", "stopping"}


def can_stop(state: RuntimeState) -> bool:
    return state == "running"


class TaskRuntime(QObject):
    state_changed, user_failed, _finished = Signal(str), Signal(str), Signal(str)
    config_error_occurred = Signal(ConfigError)
    state: RuntimeState = "stopped"
    _thread: threading.Thread | None = None
    is_running = property(lambda self: runtime_active(self.state))

    def __init__(self) -> None:
        super().__init__()
        self._finished.connect(self._set)

    @Slot(str)
    def _set(self, state: RuntimeState) -> None:
        if not runtime_active(state):
            self._thread = None
        self.state = state
        self.state_changed.emit(state)

    def start(self) -> bool:
        if self.is_running:
            return False
        self._stop_event = ev = threading.Event()
        try:
            (t := threading.Thread(target=self._thread_main, args=(ev,), name="anyio-main", daemon=True)).start()
        except RuntimeError:
            logger.exception("Cannot start GUI runtime worker")
            t = None
        self._thread = t
        self._set("running" if t else "error")
        return t is not None

    def stop(self) -> None:
        if can_stop(self.state):
            self._stop_event.set()
            self._set("stopping")

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _thread_main(self, stop_event: threading.Event) -> None:
        async def wait_stop(tg: Any) -> None:
            await anyio.to_thread.run_sync(stop_event.wait, abandon_on_cancel=True)
            tg.cancel_scope.cancel()

        async def runner() -> Literal["stopped", "error"]:
            async with anyio.create_task_group() as tg:
                tg.start_soon(wait_stop, tg)
                try:
                    return "stopped" if await run_painter(self.user_failed.emit) else "error"
                except ConfigError as exc:
                    logger.exception("Configuration error in GUI runtime; section={}", exc.section)
                    self.config_error_occurred.emit(exc)
                    return "error"
                finally:
                    tg.cancel_scope.cancel()
            return "stopped"

        try:
            st: Literal["stopped", "error"] = anyio.run(runner)
        except Exception:
            st = "error"
            logger.exception("GUI background runtime crashed; stop={}", stop_event.is_set())
        finally:
            stop_event.set()
            self._finished.emit(st)


class LogEntry(NamedTuple):
    text: str
    level_no: int
    sequence: int


class LogBridge(QObject):
    new_entry = Signal(object)

    def __init__(self, max_entries: int = 2000) -> None:
        super().__init__()
        self._lock, self._sequence = threading.Lock(), 0
        self._sink_id: int | None = None
        self._buffer: deque[LogEntry] = deque(maxlen=max_entries)

    @property
    def buffer(self) -> tuple[LogEntry, ...]:
        with self._lock:
            return tuple(self._buffer)

    def latest_sequence(self) -> int:
        with self._lock:
            return self._sequence

    def connect_receiver(self, receiver: Callable[[LogEntry], None]) -> None:
        self.new_entry.connect(receiver, Qt.ConnectionType.QueuedConnection)
        for entry in self.buffer:
            receiver(entry)

    def _log_sink(self, message: loguru.Message) -> None:
        with self._lock:
            self._sequence += 1
            self._buffer.append(e := LogEntry(str(message).rstrip("\n"), message.record["level"].no, self._sequence))
        self.new_entry.emit(e)

    def start(self) -> None:
        if self._sink_id is None:
            f = self._log_sink
            self._sink_id = logger.add(f, format=log_format, level="TRACE", colorize=True, diagnose=False, enqueue=True)

    def stop(self) -> None:
        if self._sink_id is not None:
            logger.remove(self._sink_id)
            self._sink_id = None


class _StateModel(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)


class MainWindowState(_StateModel):
    top_left: tuple[int, int] | None = None
    size: tuple[int, int] | None = None


class CachedReleaseNotes(_StateModel):
    version: str
    release_notes: str
    release_url: str = ""
    latest_version: str = ""
    pending_first_boot: bool = False


class GUIState(_StateModel):
    main_window: MainWindowState = Field(default_factory=MainWindowState)
    dismissed_update_version: str | None = None
    last_seen_version: str | None = None
    cached_release_notes: CachedReleaseNotes | None = None
    installed_release_notes: CachedReleaseNotes | None = None


class GUIStateStore:
    def __init__(self, path: Path) -> None:
        self.path, self.load_failed = path, False

    def load(self) -> GUIState:
        self.load_failed = False
        try:
            return GUIState.model_validate_json(self.path.read_bytes())
        except (OSError, ValidationError) as exc:
            if not isinstance(exc, FileNotFoundError):
                self.load_failed = True
                logger.exception("Failed to load GUI state; file={!s}; restoring defaults", self.path)
        return GUIState()

    def save(self, state: GUIState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_document(self.path, state.model_dump(mode="json"))
        self.load_failed = False


class ConfigurationActions:
    def __init__(self, editor: Any, runtime: Any, updater: Any, interaction: Any) -> None:
        self._ed, self._rt, self._up, self._ui = editor, runtime, updater, interaction
        self._pending: Action | Literal["restart", "exiting"] | None = None

    def exit(self, source: str) -> None:
        logger.info("GUI exit requested; source={}, update_preapproved=False", source)
        self._req("exit", source)

    def install_update(self) -> None:
        self._ui.show_update_blocked() if self._rt.is_running else self._req("update")

    def _req(self, act: Action, src: str = "") -> None:
        if self._pending is not None or self._ed.is_saving:
            if act == "exit":
                logger.info("GUI exit blocked by configuration operation; source={}", src)
            self._ui.show_busy()
            if act == "update":
                self._up.emit_current_state()
            return
        self._pending = act

        def finish(ok: bool, res: SaveResult | None = None) -> None:
            self._pending = None
            if act == "start":
                self._ui.show_logs(self._rt.start()) if ok else self._ui.show_start_error(res)
            elif act == "exit":
                self._quit(src) if ok else logger.info("GUI exit blocked by unsaved configuration; source={}", src)
            elif act == "update" and not ok:
                self._up.emit_current_state()
            elif act == "update":
                self._pending = "restart"
                try:
                    self._up.install()
                finally:
                    if self._up.state != "applying":
                        self.update_failed()

        def save_cfg() -> None:
            s = act == "start"
            self._ed.request_save(lambda r: finish(r.success, r), show_message=not s, scope="start" if s else "all")

        if act in {"start", "save"}:
            save_cfg()
        elif self._ed.has_unsaved_changes():
            self._ui.confirm_unsaved(lambda ch: save_cfg() if ch == "save" else finish(ch == "discard"))
        else:
            finish(True)

    start = partialmethod(_req, "start")
    save = partialmethod(_req, "save")

    def update_failed(self) -> None:
        if self._pending == "restart":
            self._pending = None

    def restart_for_update(self) -> None:
        if self._pending == "restart" and self._up.state == "applying":
            logger.info("GUI exit requested; source=update_restart, update_preapproved=True")
            self._quit("update_restart")

    def _quit(self, src: str) -> None:
        self._pending = "exiting"
        logger.info("GUI exit accepted; source={}", src)
        self._rt.stop()
        self._ui.accept_exit(src)


class Controller:
    def __init__(
        self,
        *,
        icon: QIcon,
        bridge: LogBridge,
        runtime: TaskRuntime,
        updater: GuiUpdateController,
        tray_available: bool,
        on_exit: Callable[[str], None],
        gui_state: GUIState,
        scheduler: AutoUpdateScheduler | None = None,
        fetch_installed_notes_on_startup: bool = False,
        on_persist_state: Callable[[], None] | None = None,
    ) -> None:
        self.runtime, self._scheduler, self._on_exit = runtime, scheduler or AutoUpdateScheduler(updater), on_exit
        self._tray_ok, self._fetch_inst, self._hinted = tray_available, fetch_installed_notes_on_startup, False
        w = self.window = MainWindow(
            icon,
            window_state=gui_state.main_window,
            latest_log_sequence=bridge.latest_sequence,
            on_start=lambda: self.actions.start(),
            on_stop=runtime.stop,
            on_save=lambda: self.actions.save(),
            on_update=lambda: self.updates.handle_update_action(),
            on_exit=lambda: self.actions.exit("window"),
            on_show_release_notes=lambda inst: self.updates.show_release_notes(installed=inst),
        )
        act = self.actions = ConfigurationActions(w.config_editor, runtime, updater, self)
        self.updates = UpdateCoordinator(w, updater, act, self._tray_msg, gui_state, on_persist_state=on_persist_state)
        w.config_editor.config_saved.connect(lambda: self._scheduler.sync(self._auto_update_check_enabled()))
        w.set_close_to_tray(tray_available)
        w.hidden_to_tray.connect(self._show_tray_hint)
        bridge.connect_receiver(w.append_log)
        runtime.state_changed.connect(self._on_runtime)
        runtime.config_error_occurred.connect(self.handle_config_error)
        runtime.user_failed.connect(self._on_user_fail)
        self.tray = AppTrayIcon(icon, parent=w)
        self.tray.setToolTip(APP_NAME)
        self.tray.setup_menu(w.show_main_window, act.start, runtime.stop, lambda: act.exit("tray"))

    def start(self) -> None:
        if self._tray_ok:
            self.tray.show()
        self.window.show_main_window()
        self._scheduler.sync(en := self._auto_update_check_enabled())
        self.updates.start(fetch_installed_notes=self._fetch_inst, auto_check=en)

    def close(self) -> None:
        self.updates.close()
        self.tray.hide()
        try:
            self.window.config_editor.finish_pending_save()
        finally:
            for fn in (self._scheduler.stop, self.window.allow_exit, self.window.close, self.window.deleteLater):
                fn()

    @staticmethod
    def _cfg_flag(attr: str) -> bool:
        try:
            return bool(getattr(GlobalConfig.load(), attr))
        except Exception:
            logger.exception("Failed to read {}; file={!s}", attr, GLOBAL_CONFIG_FILE)
            return False

    _auto_update_check_enabled = staticmethod(lambda: Controller._cfg_flag("check_update"))
    _desktop_notifications_enabled = staticmethod(lambda: not Controller._cfg_flag("disable_notifications"))

    def _tray_msg(self, msg: str, icon: QSystemTrayIcon.MessageIcon, timeout: int = 10000) -> bool:
        if ok := self._tray_ok and self._desktop_notifications_enabled():
            self.tray.showMessage(APP_NAME, msg, icon, timeout)
        return ok

    def _bar(self, lvl: str, tk: str, msg: str | None = None, dur: int = 10000, f: str = "", mk: str = "") -> None:
        if f and not self.window.isVisible():
            self.window.show_main_window()
        if f == "cfg":
            self.window.goto_config_page()
        ori, pos, body = Qt.Orientation.Horizontal, InfoBarPosition.TOP, msg or tr(mk or f"{tk}.content")
        getattr(InfoBar, lvl)(tr(f"{tk}.title"), body, orient=ori, position=pos, duration=dur, parent=self.window)

    show_update_blocked = partialmethod(_bar, "warning", "controller.update_blocked", dur=5000)
    show_busy = partialmethod(_bar, "info", "config.unsaved", dur=5000, f="show", mk="config.save.busy")

    def _on_runtime(self, state: RuntimeState) -> None:
        self.window.set_runtime_state(state)
        self.tray.set_runtime_state(state)
        if state == "error" and (not self.window.isVisible() or self.window.isMinimized()):
            self._tray_msg(tr("controller.runtime.failed"), QSystemTrayIcon.MessageIcon.Warning)

    def _on_user_fail(self, identifier: str) -> None:
        msg = tr("controller.runtime.user_failed", identifier=identifier)
        if not self.window.isVisible() or self.window.isMinimized():
            self._tray_msg(msg, QSystemTrayIcon.MessageIcon.Warning)
        else:
            self._bar("warning", "controller.runtime", msg)

    def _show_tray_hint(self) -> None:
        if not self._hinted:
            self._hinted = self._tray_msg(tr("tray.background_hint"), QSystemTrayIcon.MessageIcon.Information, 5000)

    def handle_config_error(self, exc: ConfigError) -> None:
        m = "GUI runtime configuration error; section={}, running={}"
        logger.opt(exception=exc).error(m, exc.section, self.runtime.is_running)
        self._bar("error", "controller.config_error", tr("controller.config_error.content", detail=str(exc)), f="cfg")

    def show_start_error(self, result: SaveResult) -> None:
        self._bar("warning", "controller.invalid_config", result.error, -1, f="cfg")
        self.window.config_editor.focus_save_error(result)

    def show_logs(self, started: bool) -> None:
        if not started:
            lvl, k = ("error", "failed") if self.runtime.state == "error" else ("info", "already_running")
            self._bar(lvl, "controller.runtime", tr(f"controller.runtime.{k}"), 10000 if lvl == "error" else 5000)
        self.window.goto_logs_page()

    def confirm_unsaved(self, callback: Callable[[Confirmation], None]) -> None:
        self.window.show_main_window()
        self.window.goto_config_page()
        mb, b = QMessageBox, QMessageBox.StandardButton
        dlg = mb(mb.Icon.Question, tr("config.unsaved.title"), tr("config.unsaved.content"), parent=self.window)
        mp: dict[Any, Confirmation] = {b.Save: "save", b.Discard: "discard", b.Cancel: "cancel"}
        for sb, ch in mp.items():
            dlg.addButton(sb).setText(tr(f"config.unsaved.{ch}"))
        dlg.setDefaultButton(b.Save)
        dlg.setEscapeButton(b.Cancel)

        def done(_r: int) -> None:
            dlg.deleteLater()
            callback(mp.get(dlg.standardButton(btn), "cancel") if (btn := dlg.clickedButton()) else "cancel")

        dlg.finished.connect(done)
        dlg.open()

    def accept_exit(self, source: str) -> None:
        if source == "update_restart":
            self.updates.prepare_restart()
        self.window.allow_exit()
        self._on_exit(source)
