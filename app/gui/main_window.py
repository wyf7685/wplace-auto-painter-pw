import math
import re
from typing import Any, override
lazy import contextlib
lazy from collections import deque
lazy from collections.abc import Callable, Iterable, Iterator

import qfluentwidgets as qf
from PySide6.QtCore import QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QTextCharFormat
from PySide6.QtWidgets import QApplication, QSystemTrayIcon, QWidget
from qfluentwidgets import FluentWindow
lazy from PySide6 import QtCore, QtGui, QtSvg, QtWidgets

lazy from app.const import APP_NAME, REPOSITORY_RELEASES_URL, REPOSITORY_URL
lazy from app.i18n import tr
lazy from app.log import logger
lazy from app.version import get_commit_hash, get_version_display

lazy from . import update as um
lazy from .config import ConfigEditorWidget
lazy from .controller import LogEntry, MainWindowState, RuntimeState, can_stop, runtime_active
lazy from .update import ReleaseNotesDialog, StyledMarkdownBrowser, _box, _hook_theme, _set

type _Cb = Callable[[], None]
COFFEE_STICKER_NAME, _MAX_BLOCK_COUNT = "coffee", 5000
_SPARKS = ("#ff4500", "#ffd635", "#00cc78", "#3690ea", "#b44ac0", "#ff99aa")
_MK: tuple[RuntimeState, ...] = ("stopped", "running", "stopping", "error")
_MOODS = dict(zip(_MK, ((2.4, "#b388eb"), (8.2, "#00cc78"), (3.8, "#ffa800"), (14.0, "#ff4500")), strict=True))
_SGR_RE = re.compile(r"(\x1b\[[0-9;]*m)")
_PAL_HEX = "0c0c0cc50f1f13a10ec19c000037da8817983a96ddcccccc767676e7485616c60cf9f1a53b78ffb4009e61d6d6f2f2f2"
_PALETTE = tuple(QColor(f"#{_PAL_HEX[i : i + 6]}") for i in range(0, 96, 6))
DEFAULT_FG, LOG_BG, _WEIGHTS = QColor("#f2f2f2"), QColor("#1e1e1e"), {1: 700, 2: 300, 22: 400}
_BASE_FMT = QTextCharFormat()
_BASE_FMT.setForeground(DEFAULT_FG)


def build_coffee_sticker_svg(state: RuntimeState, t: float, boop: float, *, dark: bool) -> bytes:
    def d(x: float, y: float, w: float, c: str, rx: float = 1.0, op: float | None = None) -> str:
        ex = "" if op is None else f" fill-opacity='{op:.2f}'"
        return f'<rect x="{x:.1f}" y="{y:.1f}" width="{w}" height="{w}" rx="{rx}" fill="{c}"{ex}/>'

    sin, cos, sp, (spd, acc) = math.sin, math.cos, _SPARKS, _MOODS[state]
    bob, dx = sin(t * spd) * (2.2 if state == "running" else 1.3), (sin(t * 28.0) * 2.0 if state == "error" else 0.0)
    sx, out = 1.0 + boop * 0.15 * sin(boop * math.pi * 2.0), ("#141820" if dark else "#222630")
    mug = "#ff8585" if state == "error" else ("#c792ea" if dark else "#b388eb")
    p = f'stroke="{out}" stroke-width="2.6" stroke-linecap="round"'
    mouth = '<path d="M27.5 43.2 L30 41.2 L32.5 43.2 L30 46 Z" fill="#ff7aa2"/>'
    if state == "error":
        eyes = f'<path d="M21.5 33.5l4.2 4.2m0-4.2l-4.2 4.2M34 33.5l4.2 4.2m0-4.2l-4.2 4.2" {p}/>'
        mouth = f'<path d="M27.5 44.5 Q30 42.5 32.5 44.5" fill="none" stroke="{out}" stroke-width="2.2"/>'
    elif state == "stopping" or (state == "stopped" and (t % 3.4) > 3.24):
        eyes = f'<path d="M21.5 36h4.6M34 36h4.6" {p}/>'
    elif state == "running":
        eyes = f'<path d="M21.2 37l2.5-2.6 2.5 2.6M33.8 37l2.5-2.6 2.5 2.6" fill="none" {p}/>'
    else:
        es, ht = f'width="4.2" height="5.2" rx="1.5" fill="{out}"', 'width="1.6" height="1.6" fill="#fff"'
        eyes = f'<rect x="22" y="33.5" {es}/><rect x="34" y="33.5" {es}/><rect x="22.8" y="34.2" {ht}/>'
        eyes += f'<rect x="34.8" y="34.2" {ht}/>'
    s1, s2, fx = (x := (t * (11.0 if state == "running" else 4.2)) % 10.0), (x + 5.0) % 10.0, ""
    if state == "running":
        fx = "".join(d(30 + cos(a := t * 2.8 + i * 2.094) * 25.5, 30 + sin(a) * 24, 4.2, sp[i]) for i in range(3))
    elif state == "error":
        fx = d(46, 8, 8, "#ff4500", 2) + '<rect x="48.8" y="10" width="2.4" height="3.6" fill="#fff"/>'
        fx += '<rect x="48.8" y="14.4" width="2.4" height="1.2" fill="#fff"/>'
    if (b := boop) > 0.02:
        r = 31.0 - b * 23.0
        fx += "".join(d(30 + cos(a := b * 1.2 + i * 1.047) * r, 30 + sin(a) * r, 4, sp[i], 0.8, b) for i in range(6))
    c1, c2 = ("#00cc78" if state == "running" else acc), ("#3690ea" if state != "error" else "#ffd635")
    o1, o2 = max(0.0, min(0.9, 1 - s1 / 10)), max(0.0, min(0.85, 1 - s2 / 10))
    ao, so = (".16", ".28") if dark else (".11", ".14")
    chk = 'width="3.8" height="2" rx="1" fill="#ff9ebb" fill-opacity=".65"'
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="29" fill="{acc}"'
        f' fill-opacity="{ao}"/><ellipse cx="30" cy="54" rx="16" ry="3.2" fill="#181c24" fill-opacity="{so}"/>'
        f"{d(21 - s1 * 0.15, 19 - s1, 4.4, c1, 1.2, o1)}{d(31 + s2 * 0.15, 17.5 - s2, 4, c2, 1.2, o2)}"
        f'<g transform="translate({32 + dx:.2f} {32 + bob:.2f}) scale({sx:.3f} {2 - sx:.3f}) translate(-32 -32)">'
        f'<rect x="43" y="28.5" width="9" height="14" rx="4.5" fill="none" stroke="{out}" stroke-width="3.4"/>'
        f'<rect x="15" y="24" width="30" height="26.5" rx="6" fill="{mug}" stroke="{out}" stroke-width="2.8"/>'
        f'<rect x="18" y="22.2" width="24" height="4.6" rx="2.2" fill="#6f4e37" stroke="{out}" stroke-width="2"/>'
        '<rect x="18.5" y="29.5" width="2.8" height="14" rx="1.4" fill="#fff" fill-opacity=".38"/>'
        f'<rect x="18.2" y="38.8" {chk}/><rect x="38.4" y="38.8" {chk}/>{eyes}{mouth}</g>{fx}</svg>'
    ).encode()


class PixelStickerWidget(QWidget):
    booped = Signal()

    def __init__(self, parent: QWidget | None = None, *, size: int = 32) -> None:
        super().__init__(parent)
        self.runtime_state: RuntimeState = "stopped"
        self._t, self._boop, self._renderer, self._timer = 0.0, 0.0, QtSvg.QSvgRenderer(self), QTimer(self, interval=40)
        self._timer.timeout.connect(self._tick)
        cur = Qt.CursorShape.PointingHandCursor
        _set(self, fixedSize=(size, size), cursor=cur, toolTip=tr("sticker.coffee.tooltip"))
        _hook_theme(self, self._refresh)

    def set_runtime_state(self, state: RuntimeState) -> None:
        self.runtime_state = state
        self._refresh()

    def boop(self) -> None:
        self._boop = 1.0
        self._refresh()
        self.booped.emit()

    def _refresh(self, *_a: object) -> None:
        svg = build_coffee_sticker_svg(self.runtime_state, self._t, self._boop, dark=qf.isDarkTheme())
        self._renderer.load(QtCore.QByteArray(svg))
        self.update()

    def _tick(self) -> None:
        if not self.isVisible() or ((w := self.window()) is not None and w.isMinimized()):
            self._timer.stop()
            return
        self._t, self._boop = self._t + 0.04, (max(0.0, self._boop - 0.085) if self._boop > 0.0 else 0.0)
        self._refresh()

    @override
    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        self._timer.isActive() or self._timer.start()

    @override
    def hideEvent(self, event: QtGui.QHideEvent) -> None:
        self._timer.stop()
        super().hideEvent(event)

    @override
    def mousePressEvent(self, e: QtGui.QMouseEvent) -> None:
        (self.boop(), e.accept()) if e.button() == Qt.MouseButton.LeftButton else super().mousePressEvent(e)

    @override
    def paintEvent(self, event: QtGui.QPaintEvent) -> None:
        (p := QtGui.QPainter(self)).setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        self._renderer.render(p, QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5))
        p.end()


class AboutPage(qf.SmoothScrollArea):
    _dl_ctx: tuple[str, str, str] | None = None

    def __init__(
        self,
        icon: QtGui.QIcon,
        on_update: _Cb,
        parent: QWidget | None = None,
        *,
        on_show_release_notes: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_notes = on_show_release_notes
        (mono := QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)).setPointSize(10)
        _set(self, objectName="AboutPage", widgetResizable=True, frameShape=QtWidgets.QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = _set(QWidget(self), objectName="AboutPageContent")
        for x in (self, self.viewport(), content):
            x.setStyleSheet("background:transparent;border:none")
        self.setWidget(content)
        fi, af, vc = qf.FluentIcon, Qt.AlignmentFlag, Qt.AlignmentFlag.AlignVCenter
        hb, vb, pb_ = QtWidgets.QHBoxLayout, QtWidgets.QVBoxLayout, qf.PushButton
        hdr = qf.ElevatedCardWidget(self)
        ico = _set(QtWidgets.QLabel(hdr), fixedSize=(72, 72), pixmap=icon.pixmap(64, 64))
        bl = _set(qf.CaptionLabel(tr("about.build", version=get_version_display()), hdr), font=mono)
        tl = _box(vb(), qf.TitleLabel(APP_NAME, hdr), qf.BodyLabel(tr("about.description"), hdr), bl, None)
        st_w = self.sticker = PixelStickerWidget(hdr, size=56)
        rn = "update.release_notes."
        btn = self.current_release_notes_button = _set(pb_(fi.DOCUMENT, tr(f"{rn}view_current"), hdr), visible=False)
        btn.clicked.connect(lambda: self._on_notes and self._on_notes(True))
        _box(hb(hdr), (ico, 0, af.AlignTop), (tl, 1), (st_w, 0, vc), (btn, 0, vc), m=(24, 22, 24, 22), sp=20)
        grp = qf.SettingCardGroup(tr("about.section.application"), self)
        uc = self.update_card = qf.PrimaryPushSettingCard(
            tr("update.action.check"), fi.UPDATE, tr("update.title"), tr("update.state.idle"), grp
        )
        pb = self.update_progress_bar = _set(qf.ProgressBar(uc), minimumWidth=240, visible=False)
        uc.vBoxLayout.addWidget(pb)
        uc.clicked.connect(on_update)
        sha, ru, rr = get_commit_hash(), REPOSITORY_URL, REPOSITORY_RELEASES_URL
        ls = [(ru, fi.GITHUB, "about.repository", ""), (rr, fi.CLOUD_DOWNLOAD, "about.releases", "")]
        sha and ls.insert(0, (f"{ru}/commit/{sha}", fi.CODE, "about.commit", sha))
        hl = [qf.HyperlinkCard(u, tr("about.open"), ic, tr(k), d or tr(f"{k}.description"), grp) for u, ic, k, d in ls]
        for c in hl:
            c.linkButton.setIcon(fi.LINK)
        ti = Qt.TextInteractionFlag.TextSelectableByMouse
        sha and _set(hl[0].contentLabel, textInteractionFlags=ti, toolTip=sha, font=mono)
        cc = hl.pop(0) if sha else qf.SettingCard(fi.CODE, tr("about.commit"), tr("about.commit.unknown"), grp)
        lic = qf.SettingCard(fi.CERTIFICATE, tr("about.license"), tr("about.license.description"), grp)
        grp.addSettingCards([cc, uc, *hl, lic])
        rc = self.release_notes_card = _set(qf.ElevatedCardWidget(self), visible=False)
        self.release_notes_title = qf.StrongBodyLabel("", rc)
        eb = self.expand_release_notes_button = _set(
            pb_(fi.DOCUMENT, tr(f"{rn}expand"), rc), visible=bool(self._on_notes)
        )
        eb.clicked.connect(lambda: self._on_notes and self._on_notes(False))
        nb = self.release_notes_browser = _set(StyledMarkdownBrowser(rc), minimumHeight=180, maximumHeight=440)
        _box(vb(rc), _box(hb(), (self.release_notes_title, 1), eb), nb, m=(24, 20, 24, 20))
        _box(vb(content), hdr, grp, rc, None, m=(36, 32, 36, 36), sp=24)

    def set_current_release_notes_available(self, available: bool) -> None:
        self.current_release_notes_button.setVisible(available and self._on_notes is not None)

    def set_runtime_state(self, state: RuntimeState) -> None:
        self.sticker.set_runtime_state(state)

    def set_update_state(self, snapshot: um.UpdateSnapshot) -> None:
        st, ver, lat = snapshot.state, snapshot.version, snapshot.latest_version
        in_act, uc, pb = st in um.ACTIONABLE_UPDATE_STATES, self.update_card, self.update_progress_bar
        ck = f"update.intermediate.{st}" if um.is_intermediate(ver, lat) and in_act else f"update.state.{st}"
        uc.button.setText(tr(f"update.action.{um.UPDATE_BUTTON_ACTION_MAP.get(st, 'check')}", version=ver))
        uc.contentLabel.setText(tr(ck, version=ver, latest=lat, percent=0))
        self._dl_ctx = (ck, ver, lat) if (dl := st == "downloading") else None
        _set(pb, visible=dl, value=0)
        uc.button.setEnabled(st not in {"checking", "downloading", "applying"})
        self.release_notes_card.setVisible(show := bool(ver and in_act))
        show and self.release_notes_title.setText(tr("update.release_notes.title", version=ver))
        ph = tr("update.release_notes.empty") if show else ""
        self.release_notes_browser.set_markdown(snapshot.release_notes if show else "", empty_placeholder=ph)

    def set_update_progress(self, downloaded: int, total: int) -> None:
        if self._dl_ctx is not None:
            k, ver, lat = self._dl_ctx
            pct = um.download_percent(downloaded, total)
            self.update_card.contentLabel.setText(tr(k, version=ver, latest=lat, percent=pct))
            _set(self.update_progress_bar, visible=True, value=pct)


def iter_segments(text: str) -> Iterable[tuple[str, QTextCharFormat]]:
    fmt = QTextCharFormat(_BASE_FMT)
    for tok in _SGR_RE.split(text):
        if not tok:
            continue
        if tok[0] != "\x1b":
            yield tok, fmt
            continue
        fmt = QTextCharFormat(fmt)
        it: Iterator[int] = iter([int(p) if len(p) <= 3 else 999 for p in tok[2:-1].split(";") if p] or [0])
        for p in it:
            if p == 0:
                fmt = QTextCharFormat(_BASE_FMT)
            elif p in _WEIGHTS:
                fmt.setFontWeight(_WEIGHTS[p])
            elif p in {3, 23, 4, 24, 9, 29}:
                {3: fmt.setFontItalic, 4: fmt.setFontUnderline, 9: fmt.setFontStrikeOut}[p % 20](p < 20)
            elif p in {39, 49}:
                fmt.setForeground(DEFAULT_FG) if p == 39 else fmt.clearBackground()
            elif p in {38, 48}:
                col: QColor | None = None
                with contextlib.suppress(StopIteration):
                    if (mode := next(it)) == 5:
                        if 0 <= (n := next(it)) <= 15:
                            col = _PALETTE[n]
                        elif 16 <= n <= 231:
                            m = n - 16
                            col = QColor(*(0 if c == 0 else 55 + c * 40 for c in (m // 36, (m // 6) % 6, m % 6)))
                        elif 232 <= n <= 255:
                            col = QColor(v := 8 + (n - 232) * 10, v, v)
                    elif mode == 2:
                        rgb = (next(it), next(it), next(it))
                        col = QColor(*rgb) if all(0 <= c <= 255 for c in rgb) else None
                col is not None and (fmt.setForeground if p == 38 else fmt.setBackground)(col)
            elif (p // 10) in {3, 4, 9, 10} and p % 10 <= 7:
                col = _PALETTE[p % 10 + (8 if p >= 90 else 0)]
                (fmt.setForeground if p // 10 in {3, 9} else fmt.setBackground)(col)


class AnsiLogViewer(QWidget):
    def __init__(self, *, latest_sequence: Callable[[], int]) -> None:
        super().__init__()
        self._latest_seq, self._last_seq, self._blocks, self._min_lvl, self._first = latest_sequence, 0, 0, 0, True
        self._entries: deque[tuple[LogEntry, int]] = deque()
        css, fnt = f"QTextEdit{{background-color:{LOG_BG.name()}}}", QtGui.QFont("Consolas", 9)
        tx = self._text = _set(qf.TextEdit(), readOnly=True, styleSheet=css, font=fnt)
        tx.document().setMaximumBlockCount(_MAX_BLOCK_COUNT)
        cb = self._level_filter = qf.ComboBox()
        cb.addItem(tr("log.all_levels"), userData=0)
        for n in ("TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"):
            cb.addItem(n, userData=logger.level(n).no)
        cb.currentIndexChanged.connect(self._on_lvl)
        ac = self._auto_scroll = _set(qf.CheckBox(tr("log.auto_scroll")), checked=True)
        (clr := qf.PushButton(tr("log.clear"))).clicked.connect(self.clear)
        bar = _box(QtWidgets.QHBoxLayout(), qf.BodyLabel(tr("log.minimum_level")), cb, ac, None, clr)
        _box(QtWidgets.QVBoxLayout(self), bar, tx, m=(10, 10, 10, 10))

    @Slot(object)
    def append_entry(self, entry: LogEntry) -> None:
        if entry.sequence <= self._last_seq:
            return
        self._last_seq, t = entry.sequence, entry.text
        b = t.count("\n") + t.count("\r") - t.count("\r\n") + t.count("\u2029") + 1
        self._entries.append((entry, b))
        self._blocks += b
        op, mm = QtGui.QTextCursor.MoveOperation, QtGui.QTextCursor.MoveMode
        while self._blocks > _MAX_BLOCK_COUNT and len(self._entries) > 1:
            ev, eb = self._entries.popleft()
            self._blocks -= eb
            if ev.level_no >= self._min_lvl:
                if eb >= self._text.document().blockCount():
                    self._text.clear()
                    self._first = True
                else:
                    (c := self._text.textCursor()).movePosition(op.Start)
                    c.movePosition(op.NextBlock, mm.KeepAnchor, eb)
                    c.removeSelectedText()
        entry.level_no >= self._min_lvl and self._write((t,))

    def _write(self, texts: Iterable[str], *, reset: bool = False) -> None:
        tx, end = self._text, QtGui.QTextCursor.MoveOperation.End
        pos = (sb := tx.verticalScrollBar()).value()
        if reset:
            tx.setUpdatesEnabled(False)
            tx.clear()
            self._first = True
        c = tx.textCursor()
        not reset and c.movePosition(end)
        c.beginEditBlock()
        try:
            for t in texts:
                if self._first:
                    self._first = False
                else:
                    c.insertBlock()
                for seg, fmt in iter_segments(t):
                    c.insertText(seg, fmt)
        finally:
            c.endEditBlock()
            reset and tx.setUpdatesEnabled(True)
        tx.moveCursor(end) if self._auto_scroll.isChecked() else (reset and sb.setValue(pos))

    @Slot()
    def _on_lvl(self) -> None:
        self._min_lvl = int(self._level_filter.currentData())
        self._write((e.text for e, _ in self._entries if e.level_no >= self._min_lvl), reset=True)

    def clear(self) -> None:
        self._last_seq, self._blocks, self._first = max(self._last_seq, self._latest_seq()), 0, True
        self._entries.clear()
        self._text.clear()


class ToolRowWidget(QWidget):
    state_changed = Signal(str)

    def __init__(self, parent: QWidget, on_start: _Cb, on_stop: _Cb, on_save: _Cb, on_exit: _Cb) -> None:
        super().__init__(parent)
        pb = qf.PushButton
        self.start_btn = qf.PrimaryPushButton(tr("main.action.start"))
        self.stop_btn = _set(pb(tr("main.action.stop")), enabled=False)
        self.save_btn, self.exit_btn = pb(tr("main.action.save_config")), pb(tr("main.action.exit"))
        self.sticker = PixelStickerWidget(self, size=28)
        self.status_label = qf.CaptionLabel(tr("main.status", state=tr("runtime.state.stopped")))
        bs = (self.start_btn, self.stop_btn, self.save_btn, self.exit_btn)
        fns = (on_start, on_stop, on_save, lambda: (logger.info("User clicked GUI exit button"), on_exit()))
        for b, fn in zip(bs, fns, strict=True):
            b.clicked.connect(fn)
        _box(QtWidgets.QHBoxLayout(self), *bs, None, self.sticker, self.status_label, m=(0, 0, 0, 0), sp=8)
        self.state_changed.connect(self.set_runtime_state)

    def set_runtime_state(self, state: RuntimeState) -> None:
        self.start_btn.setEnabled(not runtime_active(state))
        self.stop_btn.setEnabled(can_stop(state))
        self.sticker.set_runtime_state(state)
        self.status_label.setText(tr("main.status", state=tr(f"runtime.state.{state}", state=state)))


class AppTrayIcon(QSystemTrayIcon):
    _on_show: _Cb = staticmethod(lambda: None)

    def setup_menu(self, on_show: _Cb, on_start: _Cb, on_stop: _Cb, on_exit: _Cb) -> None:
        self._on_show, menu, fi, acts = on_show, qf.SystemTrayMenu(), qf.FluentIcon, []
        i1, i2, i3 = fi.APPLICATION, fi.PLAY, fi.PAUSE
        ex = (fi.POWER_BUTTON, "tray.exit", lambda: (logger.info("User triggered tray exit action"), on_exit()))
        for ic, k, fn in ((i1, "tray.open", on_show), (i2, "tray.start", on_start), (i3, "tray.stop", on_stop), ex):
            k == "tray.exit" and menu.addSeparator()
            (a := qf.Action(ic, tr(k))).triggered.connect(fn)
            menu.addAction(a)
            acts.append(a)
        _, self.start_action, self.stop_action, _ = acts
        self.setContextMenu(menu)
        self.set_runtime_state("stopped")
        self.activated.connect(lambda r: r == QSystemTrayIcon.ActivationReason.DoubleClick and self._on_show())

    def set_runtime_state(self, state: RuntimeState) -> None:
        self.start_action.setEnabled(not runtime_active(state))
        self.stop_action.setEnabled(can_stop(state))


class MainWindow(FluentWindow):
    hidden_to_tray, shown, obscured = Signal(), Signal(), Signal()
    dismissal_changed = Signal(str, bool)
    _about_content: AboutPage | None = None
    _notes_dialog: ReleaseNotesDialog | None = None
    _runtime_state: RuntimeState = "stopped"
    _update_progress: tuple[int, int] | None = None
    _dismissed_version: str | None = None
    _allow_close, _loaded_props, _has_cur_notes, _close_to_tray = False, False, False, True

    def __init__(
        self,
        icon: QtGui.QIcon,
        *,
        latest_log_sequence: Callable[[], int],
        on_start: _Cb,
        on_stop: _Cb,
        on_save: _Cb,
        on_update: _Cb,
        on_exit: _Cb,
        on_show_release_notes: Callable[[bool], None] | None = None,
        window_state: MainWindowState | None = None,
    ) -> None:
        super().__init__()
        self._window_state = window_state or MainWindowState()
        self._on_update, self._on_exit, self._on_notes = on_update, on_exit, on_show_release_notes
        self._tool_rows: list[ToolRowWidget] = []
        self._update_state = um.UpdateSnapshot("idle")
        _set(self, windowTitle=tr("main.window_title", app_name=APP_NAME), windowIcon=icon)
        self.resize(1160, 760)
        self.navigationInterface.setExpandWidth(120)
        ce, lv = ConfigEditorWidget(), AnsiLogViewer(latest_sequence=latest_log_sequence)
        self.config_editor, self.log_viewer, fi, pages = ce, lv, qf.FluentIcon, []
        for content, name, ic, k in ((ce, "ConfigPage", fi.SETTING, "config"), (lv, "LogsPage", fi.DOCUMENT, "logs")):
            pg = _set(QWidget(self), objectName=name)
            self._tool_rows.append(r := ToolRowWidget(self, on_start, on_stop, on_save, on_exit))
            _box(QtWidgets.QVBoxLayout(pg), r, content, m=(16, 12, 16, 16), sp=10)
            self.addSubInterface(pg, ic, tr(f"main.nav.{k}"))
            pages.append(pg)
        self.config_page, self.logs_page = pages
        ap = self.about_page = _set(QWidget(self), objectName="AboutPage")
        item = self.addSubInterface(ap, fi.INFO, tr("main.nav.about"), position=qf.NavigationItemPosition.BOTTOM)
        att, b = Qt.WidgetAttribute.WA_TransparentForMouseEvents, qf.DotInfoBadge.error(parent=item.itemWidget)
        bd = self._badge = _set(b, attribute=att, fixedSize=(7, 7), visible=False)
        bd.move(26, 3)
        self.switchTo(self.config_page)

    @override
    def switchTo(self, interface: QWidget) -> None:
        if interface is self.about_page and self._about_content is None:
            ap, n = self.about_page, self._on_notes
            c = self._about_content = AboutPage(self.windowIcon(), self._on_update, ap, on_show_release_notes=n)
            _box(QtWidgets.QVBoxLayout(ap), c, m=(0, 0, 0, 0))
            c.set_runtime_state(self._runtime_state)
            c.set_current_release_notes_available(self._has_cur_notes)
            c.set_update_state(self._update_state)
            self._update_progress is not None and c.set_update_progress(*self._update_progress)
        super().switchTo(interface)
        interface is self.about_page and self._badge.hide()

    def set_runtime_state(self, state: RuntimeState) -> None:
        self._runtime_state = state
        self.config_editor.set_runtime_active(runtime_active(state))
        self._about_content and self._about_content.set_runtime_state(state)
        for row in self._tool_rows:
            row.state_changed.emit(state)

    @Slot(object)
    def append_log(self, entry: LogEntry) -> None:
        self.log_viewer.append_entry(entry)

    def goto_config_page(self) -> None:
        self.switchTo(self.config_page)

    def goto_logs_page(self) -> None:
        self.switchTo(self.logs_page)

    def _sync_badge(self) -> None:
        s, d = self._update_state, self._dismissed_version
        vis = s.state in {"available", "downloading", "ready"} and (not s.version or d != s.version)
        self._badge.setVisible(vis and self.stackedWidget.currentWidget() is not self.about_page)

    has_update_badge = property(lambda self: not self._badge.isHidden())
    notes_dialog = property(lambda self: d if (d := self._notes_dialog) is not None and not d.is_closing else None)
    has_open_installed_notes_dialog = property(lambda self: bool((d := self.notes_dialog) and d.is_installed_mode))
    can_show_notification = property(
        lambda s: s.isVisible() and not (s.isMinimized() or s.notes_dialog or QApplication.activeModalWidget())
    )

    def set_current_release_notes_available(self, available: bool) -> None:
        self._has_cur_notes = available
        self._about_content and self._about_content.set_current_release_notes_available(available)

    def show_release_notes_dialog(self, **kw: Any) -> ReleaseNotesDialog:
        kw = {"state": "current", "latest_version": "", "release_url": "", "installed_mode": False, **kw}
        kw["on_update"] = None if (inst := bool(kw["installed_mode"])) else self._on_update
        if created := (dlg := self.notes_dialog) is None:
            dlg = self._notes_dialog = ReleaseNotesDialog(self, **kw)
            dlg.dismissal_changed.connect(self.dismissal_changed.emit)
            dlg.finished.connect(lambda _r, d=dlg: self._on_dlg_closed(d))
        else:
            dlg.set_content(**kw)
        dlg.set_dismissed_version(self._dismissed_version)
        if not inst and kw["state"] == "downloading" and self._update_progress is not None:
            dlg.set_update_progress(*self._update_progress)
        dlg.open() if created else (self.isVisible() and (dlg.raise_(), dlg.activateWindow()))
        return dlg

    def _on_dlg_closed(self, dlg: ReleaseNotesDialog) -> None:
        if self._notes_dialog is dlg:
            self._notes_dialog = None
            not self._allow_close and self.can_show_notification and self.shown.emit()
        dlg.deleteLater()

    def set_dismissed_version(self, version: str | None) -> None:
        self._dismissed_version = version
        (d := self.notes_dialog) and d.set_dismissed_version(version)
        self._sync_badge()

    def set_update_state(self, snapshot: um.UpdateSnapshot) -> None:
        st = snapshot.state
        (st == "applying" or self._update_state.state == "applying") and self.config_page.setEnabled(st != "applying")
        self._update_state, self._update_progress = snapshot, None
        for tgt in (self._about_content, self.notes_dialog):
            tgt and tgt.set_update_state(snapshot)
        self._sync_badge() if st in {"available", "downloading", "ready"} else (st != "checking" and self._badge.hide())

    @Slot(int, int)
    def set_update_progress(self, downloaded: int, total: int) -> None:
        if self._update_state.state == "downloading":
            self._update_progress = (downloaded, total)
            for tgt in (self._about_content, self.notes_dialog):
                tgt and tgt.set_update_progress(downloaded, total)

    def _load_window_properties(self) -> None:
        (sz := self._window_state.size) is not None and sz[0] > 200 and sz[1] > 120 and self.resize(*sz)
        pos = self._window_state.top_left
        if pos is not None and any(s.availableGeometry().contains(QtCore.QPoint(*pos)) for s in QApplication.screens()):
            self.move(*pos)
        else:
            (fg := self.frameGeometry()).moveCenter(self.screen().availableGeometry().center())
            self.move(fg.topLeft())

    @override
    def event(self, event: QtCore.QEvent) -> bool:
        k, ok, t = event.type(), super().event(event), QtCore.QEvent.Type
        if k in (t.WindowBlocked, t.Hide) or (k == t.WindowStateChange and self.isMinimized()):
            self.obscured.emit()
        elif k in (t.WindowStateChange, t.WindowUnblocked, t.Show):
            QTimer.singleShot(0, self, self.shown.emit)
        return ok

    def show_main_window(self) -> None:
        if not self._loaded_props:
            self._loaded_props, _ = True, self._load_window_properties()
        self.show()
        self.raise_()
        self.activateWindow()

    def set_close_to_tray(self, enabled: bool) -> None:
        self._close_to_tray = enabled

    def allow_exit(self) -> None:
        self._allow_close, d, self._notes_dialog = True, self._notes_dialog, None
        d is not None and (d.close(), d.deleteLater())

    def update_state(self) -> None:
        self._window_state.top_left, self._window_state.size = (self.x(), self.y()), (self.width(), self.height())

    @override
    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        if self._allow_close:
            super().closeEvent(event)
        else:
            event.ignore()
            (self.hide(), self.hidden_to_tray.emit()) if self._close_to_tray else self._on_exit()
