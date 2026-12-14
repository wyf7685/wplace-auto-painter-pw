import html
import re
import threading
from dataclasses import dataclass
from typing import Any, Literal, cast, override
from urllib.parse import unquote
lazy import contextlib
lazy from collections.abc import Callable, Iterator
lazy from pathlib import Path

import qfluentwidgets as qf
from PySide6.QtCore import QObject, QSignalBlocker, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QDesktopServices
from PySide6.QtWidgets import QBoxLayout, QHBoxLayout, QLabel, QLayout, QWidget
lazy from PySide6.QtWidgets import QSystemTrayIcon

from app.const import INSTALL_DIR, IS_FROZEN, REPOSITORY_RELEASES_URL, REPOSITORY_URL
from app.i18n import tr
from app.version import UNKNOWN_VERSION, get_app_version, get_version_display
lazy from app.log import logger
lazy from app.update import MigrationPendingError, PreparedUpdate, UpdateInfo, UpdatePathError, UpdateService
lazy from app.utils.func import redact_url_credentials

lazy from .controller import CachedReleaseNotes, ConfigurationActions, GUIState
lazy from .main_window import MainWindow

type UpdateState = Literal[
    "idle", "unsupported", "checking", "current", "available", "downloading", "ready", "applying", "error"
]
type _TrayFn = Callable[[str, QSystemTrayIcon.MessageIcon, int], bool]
MAX_RELEASE_NOTES_CHARS, UPDATE_CHECK_INTERVAL_MS = 256_000, 6 * 60 * 60 * 1000
ACTIONABLE_UPDATE_STATES: frozenset[UpdateState] = frozenset({"available", "downloading", "ready", "applying"})
_ACT = "idle:check unsupported:open_releases checking:checking current:check_again available:download "
_ACT += "downloading:downloading ready:restart applying:applying error:retry"
_AM: Any = {k: v for k, _, v in (p.partition(":") for p in _ACT.split())}
UPDATE_BUTTON_ACTION_MAP: dict[UpdateState, str] = _AM
_UNSET: Any = object()
_FENCE_RE, _QUOTE_RE = re.compile(r"^\s*(?:>\s*)*(`{3,}|~{3,})"), re.compile(r"^\s*>\s?(.*)$")
_HEAD_RE, _LIST_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$"), re.compile(r"^([-*+]|\d+\.)\s+(.+)$")
_ALERT_RE = re.compile(r"^\s*>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$", re.IGNORECASE)
_BLK_RE = re.compile(r"^\s*(?:(?:>\s*)*(?:`{3,}|~{3,})|#{1,6}\s+|>\s?|(?:[-*+]|\d+\.)\s+)")
_REPO_RE = re.compile(r"^https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", re.IGNORECASE)
_NEW_RE = re.compile(r"\(NEW!!!\)", re.IGNORECASE)
_GH_RE = re.compile(
    r"^https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:(compare)/([^\s/?#]+)"
    r"|(issues|pull|discussions)/([1-9][0-9]*)(?:#([\w-]+))?|(commit)/([0-9a-fA-F]{7,40})(?:#[\w-]+)?"
    r"|releases/tag/([^\s/?#]+))/?$",
    re.IGNORECASE,
)
_TOK_RE = re.compile(
    r"(`+[^`]+`+)|(!)?\[([^\]]+)\]\(((?:\([^)\s]*\)|[^)\s])+)\)"
    r"|<(https?://[^>]+)>|((?<![(\[<])https?://[^\s<>\])\"']+)"
    r"|((?<![\w`/])@[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?(?![\w`]))"
    r"|((?<![\w`/&#])#[1-9][0-9]{0,6}\b)"
)


@dataclass(frozen=True, slots=True)
class ReleaseSection:
    title: str
    markdown: str


@dataclass(frozen=True, slots=True)
class UpdateSnapshot:
    state: UpdateState
    version: str = ""
    release_notes: str = ""
    latest_version: str = ""
    release_url: str = ""


def is_intermediate(version: str, latest_version: str) -> bool:
    return bool(version and latest_version and version != latest_version)


def download_percent(downloaded: int, total: int) -> int:
    return max(0, min(100, round(downloaded * 100 / total))) if total > 0 else 0


def is_safe_https_url(url: QUrl) -> bool:
    ok = url.isValid() and not url.isRelative() and url.scheme().lower() == "https" and bool(url.host())
    return ok and not url.userInfo() and not any(ord(c) < 0x20 or c.isspace() for c in url.toString())


def open_safe_https_url(url: str | QUrl) -> bool:
    u = QUrl(url) if isinstance(url, str) else url
    return QDesktopServices.openUrl(u) if is_safe_https_url(u) else False


def _set[W: QWidget](w: W, **kw: Any) -> W:
    for k, v in kw.items():
        getattr(w, f"set{k[0].upper()}{k[1:]}")(*(v if isinstance(v, tuple) else (v,)))
    return w


def _box[L: QBoxLayout](lay: L, *items: Any, m: Any = None, sp: int | None = None) -> L:
    m and lay.setContentsMargins(*m)
    sp is not None and lay.setSpacing(sp)
    for x in items:
        if x is None:
            lay.addStretch(1)
        else:
            a = x if isinstance(x, tuple) else (x,)
            (lay.addLayout if isinstance(a[0], QLayout) else lay.addWidget)(*a)
    return lay


def _hook_theme(widget: QWidget, fn: Callable[[], None]) -> None:
    def unhook() -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qf.qconfig.themeChanged.disconnect(fn)

    qf.qconfig.themeChanged.connect(fn)
    widget.destroyed.connect(unhook)
    fn()


def _iter_lines(text: str) -> Iterator[tuple[int, str, bool]]:
    fence = ""
    for i, ln in enumerate(text.split("\n")):
        if m := _FENCE_RE.match(ln):
            fence = "" if fence and m[1].startswith(fence) else (fence or m[1][0] * len(m[1]))
        yield i, ln, bool(m or fence)


def render_release_html(markdown: str, *, dark: bool = False, repository_url: str = "", accent: str = "") -> str:
    repo, esc = (repository_url or REPOSITORY_URL).rstrip("/"), html.escape
    slug = m[1].lower() if (m := _REPO_RE.match(repo)) else ""
    dk = ("#e6edf3", "#f0f6fc", "#c9d1d9", "#262c36", "#1e3a5f", "#d29922", "#484f58")
    lt = ("#24292f", "#1f2328", "#4b5563", "#eaeef2", "#ddf4ff", "#bf8700", "#d0d7de")
    fg, hfg, qfg, cbg, lbg, wb, nb = dk if dark else lt
    acc = accent or ("#4493f8" if dark else "#0969da")
    css = (
        f"<style>body{{color:{fg}}}a{{color:{acc};text-decoration:none}}h1,h2,h3,h4,h5,h6{{color:{hfg};"
        f"margin:12px 0 6px}}pre{{padding:8px 10px}}code.c,pre{{background-color:{cbg};color:{hfg};"
        f"font-family:monospace}}code.l{{background-color:{lbg};color:{acc};font-family:monospace}}"
        f"table{{margin:6px 0}}td.q{{padding:2px 0 2px 10px;color:{qfg}}}ul,ol,p{{margin:4px 0}}</style>"
    )

    def fmt(t: str) -> str:
        s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", re.sub(r"~~(.+?)~~", r"<s>\1</s>", esc(t)))
        return re.sub(r"(?<!\w)\*([^*]+)\*(?!\w)", r"<i>\1</i>", s)

    def inline(t: str) -> str:
        out, pos = [], 0
        for m in _TOK_RE.finditer(t):
            out.append(fmt(t[pos : m.start()]))
            pos, (c, img, lbl, url, ang, bare, men, iss) = m.end(), m.groups()
            if c:
                out.append(f'<code class="c">&nbsp;{esc(c.strip("`"))}&nbsp;</code>')
            elif img:
                out.append(fmt(lbl))
            elif men:
                out.append(f'<a href="https://github.com/{men[1:]}">{esc(men)}</a>')
            elif iss:
                out.append(f'<a href="{esc(repo)}/issues/{iss[1:]}">{iss}</a>' if repo else iss)
            else:
                raw = url or ang or bare
                u = raw.strip() if url else (raw if ang else raw.rstrip(".,;:!?，。；：！？）)】"))
                lb, http = (lbl if url else u), u.lower().startswith(("https://", "http://"))
                if lb.strip() == u and http:
                    sl, is_c = u, False
                    if gm := _GH_RE.match(u):
                        p = "" if slug and gm[1].lower() == slug else gm[1]
                        pre = f"{p}@" if p else ""
                        if gm[2] or gm[7]:
                            sl, is_c = f"{pre}{unquote(gm[3]) if gm[2] else gm[8][:7].lower()}", True
                        elif gm[5]:
                            cf = (gm[6] or "").startswith(("issuecomment-", "discussion_r", "pullrequestreview-"))
                            sl = f"{p}#{gm[5]}{' (comment)' if cf else ''}"
                        else:
                            sl = f"{pre}{unquote(gm[9])}"
                    inn = f'<code class="l">&nbsp;{esc(sl)}&nbsp;</code>' if is_c else esc(sl)
                    out.append(f'<a href="{esc(u)}">{inn}</a>{esc(raw[len(u) :]) if bare else ""}')
                else:
                    out.append(fmt(lb) if ":" in u and not http else f'<a href="{esc(u)}">{fmt(lb)}</a>')
        return "".join(out) + fmt(t[pos:])

    lines = markdown[:MAX_RELEASE_NOTES_CHARS].replace("\r\n", "\n").replace("\r", "\n").split("\n")
    parts, i, n = [], 0, len(lines)
    while i < n:
        ln = lines[i]
        if fm := _FENCE_RE.match(ln):
            tok = fm[1][0] * len(fm[1])
            j = next((k for k in range(i + 1, n) if (cm := _FENCE_RE.match(lines[k])) and cm[1].startswith(tok)), n)
            parts.append(f"<pre>{esc('\n'.join(lines[i + 1 : j]))}</pre>")
            i = j + 1
        elif not (s := ln.strip()):
            i += 1
        elif (hm := _HEAD_RE.match(ln)) or (len(s) >= 3 and set(s) <= {"-", "*", "_"}):
            parts.append(f"<h{(lv := len(hm[1]))}>{inline(_NEW_RE.sub('', hm[2]).strip())}</h{lv}>" if hm else "<hr>")
            i += 1
        elif _QUOTE_RE.match(ln):
            bar, qb = nb, []
            while i < n and (qm := _QUOTE_RE.match(lines[i])) and not (qb and _ALERT_RE.match(lines[i])):
                if am := _ALERT_RE.match(lines[i]):
                    bar = wb if (kd := am[1].lower()) in {"warning", "caution"} else acc
                    qb.append(f"<b>[{esc(tr(f'update.alert.{kd}'))}]</b>")
                (q := (am[2] if am else qm[1]).strip()) and qb.append(inline(q))
                i += 1
            tbl = '<table cellspacing="0" cellpadding="0" width="100%"><tr>'
            parts.append(f'{tbl}<td width="3" bgcolor="{bar}"></td><td class="q">{"<br>".join(qb)}</td></tr></table>')
        elif lm := _LIST_RE.match(ln.lstrip()):
            ul, items = lm[1] in {"-", "*", "+"}, []
            while i < n and (m2 := _LIST_RE.match(lines[i].lstrip())) and (m2[1] in {"-", "*", "+"}) == ul:
                items.append(f"<li>{inline(m2[2])}</li>")
                i += 1
            parts.append(f"<{'ul' if ul else 'ol'}>{''.join(items)}</{'ul' if ul else 'ol'}>")
        else:
            p = []
            while i < n and lines[i].strip() and not _BLK_RE.match(lines[i]):
                p.append(inline(lines[i]))
                i += 1
            parts.append(f"<p>{' '.join(p)}</p>")
    return f"{css}<div>{''.join(parts)}</div>"


def parse_release_sections(markdown: str, *, all_title: str) -> list[ReleaseSection]:
    if not (s := markdown[:MAX_RELEASE_NOTES_CHARS].replace("\r\n", "\n").replace("\r", "\n").strip()):
        return []
    hs = [(i, len(m[1]), m[2]) for i, ln, f in _iter_lines(s) if not f and (m := _HEAD_RE.match(ln)) and len(m[1]) < 4]
    if not hs:
        return [ReleaseSection(all_title, s)]
    lv = next((x for x in (1, 2, 3) if sum(1 for _, h, _ in hs if h == x) >= 2), hs[0][1])
    pts = [(i, _NEW_RE.sub("", r).strip() or all_title) for i, h, r in hs if h == lv]
    if len(pts) < 2:
        return [ReleaseSection(pts[0][1], s)]
    ls = s.split("\n")
    pre, secs = "\n".join(ls[: pts[0][0]]).strip(), [ReleaseSection(all_title, s)]
    for k, (st, ttl) in enumerate(pts):
        ch = "\n".join(ls[st : (pts[k + 1][0] if k + 1 < len(pts) else None)]).strip()
        secs.append(ReleaseSection(ttl, f"{pre}\n\n{ch}" if k == 0 and pre else ch))
    return secs


def extract_release_summary(markdown: str, *, max_lines: int = 2, max_chars: int = 120) -> str:
    picked: list[str] = []
    for _, raw, fenced in _iter_lines(markdown[:MAX_RELEASE_NOTES_CHARS].replace("\r\n", "\n").replace("\r", "\n")):
        if fenced or not (s := raw.strip()) or s.startswith("#") or set(s) <= {"-", "*", "_"}:
            continue
        if (am := _ALERT_RE.match(s)) and not (s := am[2].strip()):
            continue
        s = re.sub(r"^(?:[-*+]\s+|\d+\.\s+|(?:>\s*)+)|!\[[^\]]*\]\([^)]*\)", "", s)
        s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
        if s := re.sub(r"\s+", " ", re.sub(r"[*_~`]+", "", s)).strip():
            picked.append(s)
            if len(picked) >= max_lines:
                break
    res = " ".join(picked)
    return f"{res[: max_chars - 1].rstrip()}…" if len(res) > max_chars else res


class StyledMarkdownBrowser(qf.TextBrowser):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._raw = self._placeholder = ""
        _set(self, readOnly=True, openLinks=False, openExternalLinks=False)
        self.anchorClicked.connect(open_safe_https_url)
        self.document().setDocumentMargin(16.0)
        _hook_theme(self, self._render)

    @override
    def setSource(self, name: Any, type: Any = None) -> None: ...

    @override
    def loadResource(self, type: int, name: Any) -> object:
        return None

    def set_markdown(self, markdown: str, *, empty_placeholder: str = "") -> None:
        self._raw, self._placeholder = markdown.strip(), empty_placeholder
        self._render()

    def clear_markdown(self) -> None:
        self.set_markdown("")

    def _render(self, *_a: object) -> None:
        d = qf.isDarkTheme()
        bd, bg = ("rgba(255,255,255,.08)", "rgba(255,255,255,.025)") if d else ("rgba(0,0,0,.08)", "rgba(0,0,0,.015)")
        self.setStyleSheet(f"TextBrowser{{border:1px solid {bd};border-radius:8px;background:{bg}}}")
        if not (src := self._raw or (f"*{self._placeholder}*" if self._placeholder else "")):
            self.clear()
            return
        pos = (bar := self.verticalScrollBar()).value()
        self.setHtml(render_release_html(src, dark=d, accent=qf.themeColor().name()))
        bar.setValue(min(pos, bar.maximum()))


class ReleaseNotesDialog(qf.MessageBoxBase):
    dismissal_changed = Signal(str, bool)
    _version = _release_notes = _latest_version = ""
    _release_url, _installed_mode, _is_closing, _percent = REPOSITORY_RELEASES_URL, False, False, 0
    _dismissed_version: str | None = None
    _state: UpdateState = "current"
    _on_update: Callable[[], None] | None = None
    _sections: tuple[ReleaseSection, ...] = ()

    def __init__(self, parent: QWidget, **kw: Any) -> None:
        super().__init__(parent)
        w, vl, bl, vc = self.widget, self.viewLayout, self.buttonLayout, Qt.AlignmentFlag.AlignVCenter
        w.setMinimumSize(660, 530)
        wi = parent.window().windowIcon()
        ic = [] if wi.isNull() else [(_set(QLabel(w), fixedSize=(26, 26), pixmap=wi.pixmap(24, 24)), 0, vc)]
        tl, ob = qf.SubtitleLabel("", w), qf.PushButton(qf.FluentIcon.LINK, tr("about.releases"), w)
        self.title_label, self.open_release_button = tl, ob
        ob.clicked.connect(lambda: open_safe_https_url(self._release_url))
        hdr = _box(QHBoxLayout(), *ic, (tl, 1, vc), (ob, 0, vc), sp=10)
        bb = self._bridge_banner = self._bridge_text_label = _set(qf.BodyLabel("", w), wordWrap=True)
        tabs, nb, pb = qf.SegmentedWidget(w), _set(StyledMarkdownBrowser(w), minimumHeight=340), qf.ProgressBar(w)
        self.section_tabs, self.notes_browser, self.progress_bar = tabs, nb, pb
        _box(vl, hdr, bb, tabs, (nb, 1), pb, sp=12)
        cb, em = qf.CheckBox(tr("update.release_notes.do_not_remind"), self.buttonGroup), self.dismissal_changed.emit
        self.do_not_remind_checkbox = cb
        cb.toggled.connect(lambda c: self._version and not self._installed_mode and em(self._version, c))
        st_lbl = self.status_label = qf.CaptionLabel("", self.buttonGroup)
        while bl.count():
            bl.takeAt(0)
        bn = (cb, st_lbl, None, self.cancelButton, self.yesButton)
        _box(bl, *(None if x is None else (x, 0, vc) for x in bn), m=(24, 14, 24, 14))
        self.cancelButton.setText(tr("update.release_notes.later"))
        _hook_theme(self, self._theme)
        self.yesButton.clicked.disconnect()
        self.yesButton.clicked.connect(self._on_primary)
        kw and self.set_content(**kw)

    is_installed_mode = property(lambda self: self._installed_mode)
    is_closing = property(lambda self: self._is_closing)
    section_count = property(lambda self: len(self._sections))

    def _theme(self, *_a: object) -> None:
        dk = ("rgba(255,255,255,.05)", "rgba(255,255,255,.1)", "#e6edf3", "#9ca3af")
        lt = ("rgba(0,0,0,.03)", "rgba(0,0,0,.09)", "#1f2328", "#6b7280")
        bg, bd, fg, mu = dk if qf.isDarkTheme() else lt
        b = self._bridge_banner
        b.setStyleSheet(f"background:{bg};border:1px solid {bd};border-radius:6px;padding:8px 12px;color:{fg}")
        self.status_label.setStyleSheet(f"color:{mu};background:transparent")

    def set_dismissed_version(self, version: str | None) -> None:
        self._dismissed_version = version
        with QSignalBlocker(self.do_not_remind_checkbox):
            self.do_not_remind_checkbox.setChecked(bool(self._version) and version == self._version)

    def done(self, code: int) -> None:
        self._is_closing = True
        super().done(code)

    @override
    def closeEvent(self, e: QCloseEvent) -> None:
        self._is_closing = True
        super().closeEvent(e)

    def select_section(self, index: int) -> None:
        if 0 <= index < len(self._sections):
            self.section_tabs.setCurrentItem(f"section-{index}")
            nb = self.notes_browser
            nb.set_markdown(self._sections[index].markdown, empty_placeholder=tr("update.release_notes.empty"))
            nb.verticalScrollBar().setValue(0)

    def _on_primary(self) -> None:
        if self._installed_mode or self._on_update is None or self._state not in {"available", "ready", "error"}:
            self.accept()
            return
        self._state == "ready" and self.accept()
        self._on_update()

    def set_content(self, **kw: Any) -> None:
        ver, notes, inst = str(kw["version"]), str(kw["release_notes"]), bool(kw.get("installed_mode", False))
        chg = notes != self._release_notes or ver != self._version or not self._sections
        self._state, self._version, self._release_notes = kw.get("state", "current"), ver, notes
        self._latest_version, self._installed_mode, self._percent = str(kw.get("latest_version", "")), inst, 0
        u = str(kw.get("release_url", ""))
        self._release_url = u if u and is_safe_https_url(QUrl(u)) else REPOSITORY_RELEASES_URL
        self._on_update = None if inst else (self._on_update if (ou := kw.get("on_update", _UNSET)) is _UNSET else ou)
        t = tr("update.release_notes.updated_title" if inst else "update.release_notes.title", version=ver)
        self.setWindowTitle(t)
        self.title_label.setText(t)
        if chg:
            self._sections = tuple(parse_release_sections(notes, all_title=tr("update.release_notes.all_sections")))
            (tabs := self.section_tabs).slideAni.stop()
            for it in tabs.items.values():
                tabs.hBoxLayout.removeWidget(it)
                it.hide()
                it.deleteLater()
            tabs.items.clear()
            tabs.__dict__["_currentRouteKey"] = None
            for i, sec in enumerate(self._sections):
                tabs.addItem(f"section-{i}", sec.title, lambda _c=False, r=i: self.select_section(r))
            tabs.setVisible(len(self._sections) > 1)
            if self._sections:
                self.select_section(0)
            else:
                (nb := self.notes_browser).set_markdown(notes, empty_placeholder=tr("update.release_notes.empty"))
                nb.verticalScrollBar().setValue(0)
        self._sync()

    def set_update_state(self, s: UpdateSnapshot) -> None:
        if not self._installed_mode:
            v, u = s.version or self._version, s.release_url or self._release_url
            lat = s.latest_version or ("" if s.state not in ACTIONABLE_UPDATE_STATES else self._latest_version)
            rn = s.release_notes or (self._release_notes if s.version == self._version else "")
            self.set_content(state=s.state, version=v, release_notes=rn, latest_version=lat, release_url=u)

    def _sync(self) -> None:
        inst, st, ver, lat = self._installed_mode, self._state, self._version, self._latest_version
        dl, in_act = (not inst and st == "downloading"), st in ACTIONABLE_UPDATE_STATES
        pct, br = (self._percent if dl else 0), (not inst and is_intermediate(ver, lat) and in_act)
        args = {"version": ver, "latest": lat, "percent": pct}
        _set(self._bridge_banner, visible=br, text=tr(f"update.intermediate.{st}", **args) if br else "")
        act = not inst and self._on_update is not None and (in_act or (st == "error" and bool(ver)))
        _set(self.progress_bar, visible=dl, value=pct)
        self.do_not_remind_checkbox.setVisible(dism := bool(ver) and act and not dl)
        self.set_dismissed_version(self._dismissed_version)
        key = "update.state.current" if inst else (f"update.state.{st}" if dl or not (dism or br) else "")
        _set(self.status_label, text=(msg := tr(key, **args) if key else ""), visible=bool(msg))
        self.cancelButton.setVisible(act)
        k = f"update.action.{UPDATE_BUTTON_ACTION_MAP[st]}" if act else "update.release_notes.close"
        _set(self.yesButton, text=tr(k, version=ver), enabled=not act or st in {"available", "ready", "error"})

    def set_update_progress(self, downloaded: int, total: int) -> None:
        if not self._installed_mode and self._state == "downloading":
            self._percent = download_percent(downloaded, total)
            self._sync()


class AutoUpdateScheduler:
    def __init__(self, updater: Any, *, initial_delay_ms: int = 1000) -> None:
        self._updater, self._initial = updater, QTimer(singleShot=True, interval=initial_delay_ms)
        self._periodic = QTimer(interval=UPDATE_CHECK_INTERVAL_MS)
        for t in (self._initial, self._periodic):
            t.timeout.connect(self.check_if_due)

    def sync(self, enabled: bool) -> None:
        p = self._periodic
        self.stop() if not enabled else (not p.isActive() and (self._initial.start(), p.start()))

    def check_if_due(self) -> None:
        if self._periodic.isActive() and self._updater.state in {"idle", "current", "error"}:
            self._updater.check(notify_errors=False)

    def stop(self) -> None:
        self._initial.stop()
        self._periodic.stop()


class GuiUpdateController(QObject):
    state_changed, _done, progress_changed = Signal(object), Signal(object), Signal(int, int)
    installed_notes_loaded, installed_notes_failed = Signal(str, str, str), Signal(str, str)
    error_occurred, restart_requested = Signal(str), Signal()
    _info: UpdateInfo | None = None
    _prepared: PreparedUpdate | None = None
    _service: UpdateService | None = None
    _thread: threading.Thread | None = None
    _notes_thread: threading.Thread | None = None

    def __init__(self) -> None:
        super().__init__()
        self._state: UpdateState = "idle" if IS_FROZEN else "unsupported"
        self._done.connect(lambda cb: cb())

    @staticmethod
    def cleanup_old_helpers(*, active_ready_file: Path | None = None) -> None:
        UpdateService.cleanup_old_helpers(active_ready_file=active_ready_file)

    state = property(lambda self: self._state)

    @property
    def snapshot(self) -> UpdateSnapshot:
        i = self._info
        args = (i.manifest.version, i.release_notes, i.latest_version, i.release_url) if i else ()
        return UpdateSnapshot(self._state, *args)

    def join(self, timeout: float | None = None) -> None:
        for t in (self._thread, self._notes_thread):
            t and t.join(timeout=timeout)

    def emit_current_state(self) -> None:
        self.state_changed.emit(self.snapshot)

    def _set_state(self, state: UpdateState) -> None:
        self._state = state
        self.emit_current_state()

    def _bg(self, name: str, fn: Any, ok: Any, err: Any, st: UpdateState | None = None) -> None:
        attr = "_notes_thread" if st is None else "_thread"

        def work() -> None:
            try:
                res = fn()
            except Exception as exc:
                logger.opt(exception=exc).error("GUI update worker failed; op={}, ver={}", name, get_version_display())
                mp, up = isinstance(exc, MigrationPendingError), isinstance(exc, UpdatePathError)
                k = "migration_pending" if mp else ("no_path" if up else "")
                m = tr(f"update.error.{k}") if k else redact_url_credentials(str(exc))
                self._done.emit(lambda msg=m: (setattr(self, attr, None), err(msg)))
            else:
                self._done.emit(lambda r=res: (setattr(self, attr, None), ok(r)))

        setattr(self, attr, t := threading.Thread(target=work, name=name, daemon=True))
        st is not None and self._set_state(st)
        try:
            t.start()
        except RuntimeError as exc:
            logger.exception("Cannot start GUI update worker; op={}", name)
            setattr(self, attr, None)
            err(redact_url_credentials(str(exc)))

    def _op(self, name: str, st: UpdateState, fn: Any, notify: bool = True) -> None:
        if self._thread is not None or self._state == "applying":
            return

        def ok(res: tuple[Any, ...]) -> None:
            nxt, svc, inf, pr = res
            if not nxt:
                self.restart_requested.emit()
            else:
                self._service, self._info, self._prepared = svc, inf, pr
                self._set_state(cast("UpdateState", ("available" if inf else "current") if nxt == "?" else nxt))

        self._bg(name, fn, ok, lambda m: (self._set_state("error"), notify and m and self.error_occurred.emit(m)), st)

    def check(self, *, notify_errors: bool) -> None:
        if not IS_FROZEN:
            self._set_state("unsupported")
            return
        self._op("update-check", "checking", lambda: ("?", s := UpdateService(), s.check(), None), notify_errors)

    def download(self) -> None:
        if (i := self._info) is None:
            self.check(notify_errors=True)
            return
        s, cb = self._service or UpdateService(), self.progress_changed.emit
        self._op("update-download", "downloading", lambda: ("ready", s, i, s.prepare(i, cb)))

    def install(self) -> None:
        if self._state != "ready":
            return
        if (prep := self._prepared) is None or (svc := self._service) is None:
            logger.error("Cannot install GUI update: missing prepared payload; dir={!s}", INSTALL_DIR)
            self._set_state("error")
            self.error_occurred.emit(tr("update.error.not_prepared"))
            return
        self._op("update-install", "applying", lambda s=svc, p=prep: (s.launch_helper(p), ("", s, self._info, p))[1])

    def fetch_installed_release_notes(self, version: str) -> None:
        if version and self._notes_thread is None:
            v, ok, er, u = version, self.installed_notes_loaded.emit, self.installed_notes_failed.emit, UpdateService
            self._bg("release-notes-fetch", lambda: u().fetch_release_notes(v), lambda r: ok(v, *r), lambda m: er(v, m))


class UpdateCoordinator:
    banner: qf.InfoBar | None = None
    view_button: qf.PushButton | None = None
    _pending_ver: str | None = None
    _notified_version: str | None = None
    _startup_pending = _first_boot = False

    def __init__(
        self,
        window: MainWindow,
        updater: GuiUpdateController,
        actions: ConfigurationActions,
        show_tray_message: _TrayFn,
        gui_state: GUIState,
        *,
        on_persist_state: Callable[[], None] | None = None,
    ) -> None:
        self.window, self.updater, self.actions, self.notifications = window, updater, actions, self
        self._snapshot, self._show_tray, self._state = updater.snapshot, show_tray_message, gui_state
        self._persist = on_persist_state or (lambda: None)
        window.dismissal_changed.connect(self._set_dismissed)
        window.shown.connect(self._flush_pending)
        window.obscured.connect(lambda: self._close_banner(startup=True))
        updater.state_changed.connect(self._on_state)
        updater.installed_notes_loaded.connect(self._on_inst_loaded)
        updater.installed_notes_failed.connect(self._on_inst_failed)
        updater.progress_changed.connect(window.set_update_progress)
        updater.restart_requested.connect(actions.restart_for_update)
        updater.error_occurred.connect(self._on_err)
        window.set_dismissed_version(gui_state.dismissed_update_version)

    def _put(self, attr: str, val: object) -> None:
        getattr(self._state, attr) != val and (setattr(self._state, attr, val), self._persist())

    def _set_dismissed(self, version: str, checked: bool) -> None:
        if checked or self._state.dismissed_update_version == version:
            self._put("dismissed_update_version", version if checked else None)
        self.window.set_dismissed_version(self._state.dismissed_update_version)

    def _note(self, attr: str, v: str, n: str, u: str, lat: str = "", boot: bool = False) -> CachedReleaseNotes:
        r = CachedReleaseNotes(version=v, release_notes=n, release_url=u, latest_version=lat, pending_first_boot=boot)
        self._put(attr, r)
        return r

    def _inst_rec(self, cur: str) -> CachedReleaseNotes | None:
        if (i := self._state.installed_release_notes) and i.version == cur:
            return i
        if (c := self._state.cached_release_notes) and c.version == cur:
            return self._note("installed_release_notes", cur, c.release_notes, c.release_url)
        return None

    def _dlg(self, v: str, n: str, u: str = "", show: bool = False, **kw: Any) -> None:
        show and not self.window.isVisible() and self.window.show_main_window()
        self.window.show_release_notes_dialog(version=v, release_notes=n, release_url=u, **kw)

    def start(self, *, fetch_installed_notes: bool, auto_check: bool) -> None:
        known = bool((cur := get_app_version()) and cur != UNKNOWN_VERSION)
        self.window.set_current_release_notes_available(known)
        self.updater.emit_current_state()
        sched = False
        if (c := self._state.cached_release_notes) and c.pending_first_boot:
            self._set_dismissed(cur, False)
            if known and c.version == cur:
                self._note("installed_release_notes", cur, c.release_notes, c.release_url)
                self._first_boot = sched = True
            else:
                c.pending_first_boot = False
                self._persist()
        elif fetch_installed_notes and known and self._state.last_seen_version != cur:
            sched = self._inst_rec(cur) is not None
            if not sched and auto_check:
                self._startup_pending = True
                self.updater.fetch_installed_release_notes(cur)
        if sched:
            self._startup_pending = True
            QTimer.singleShot(0, self.window, self._open_startup)

    def _open_startup(self) -> None:
        busy = self.updater.state in {"downloading", "applying"}
        if (self._startup_pending or self._first_boot) and self.window.can_show_notification and not busy:
            self.show_release_notes(installed=True)

    def close(self) -> None:
        self._startup_pending = self._first_boot = False
        self._close_banner(pending=True)

    def prepare_restart(self) -> None:
        if (s := self._snapshot).version:
            self._note("cached_release_notes", s.version, s.release_notes, s.release_url, s.latest_version, True)
        elif (c := self._state.cached_release_notes) is not None:
            c.pending_first_boot = True
            self._persist()

    def _on_inst_loaded(self, ver: str, notes: str, url: str) -> None:
        r = self._note("installed_release_notes", ver, notes, url)
        if ver == get_app_version():
            if self.window.has_open_installed_notes_dialog:
                self._put("last_seen_version", ver)
                self._dlg(r.version, r.release_notes, r.release_url, installed_mode=True)
            else:
                self._open_startup()

    def _on_inst_failed(self, ver: str, detail: str) -> None:
        self._startup_pending = False
        if ver == get_app_version() and self.window.has_open_installed_notes_dialog:
            safe = tr("update.error.content", detail=detail).replace("@", "@\u200b").replace("#", "#\u200b")
            self._dlg(ver, safe, f"{REPOSITORY_RELEASES_URL}/tag/v{ver}", installed_mode=True)

    def _close_banner(self, *, pending: bool = False, startup: bool = False, target: Any = None) -> None:
        if target is None or self.banner is target:
            self._startup_pending = False if startup else self._startup_pending
            self._pending_ver = None if pending else self._pending_ver
            self.view_button, bar, self.banner = None, self.banner, None
            bar is not None and target is None and bar.close()

    def _bar(self, title: str, text: str, *, err: bool = False) -> qf.InfoBar:
        fn, o = (qf.InfoBar.error, Qt.Orientation.Horizontal) if err else (qf.InfoBar.info, Qt.Orientation.Vertical)
        p = qf.InfoBarPosition.TOP if err else qf.InfoBarPosition.TOP_RIGHT
        return fn(title, text, orient=o, position=p, duration=10000 if err else 15000, parent=self.window)

    def _msg(self, s: UpdateSnapshot) -> tuple[str, str]:
        k = "intermediate_title" if is_intermediate(s.version, s.latest_version) else "available_title"
        msg = extract_release_summary(s.release_notes) or tr("update.notification.available_body")
        return tr(f"update.notification.{k}", version=s.version, latest=s.latest_version), msg

    def _flush_pending(self) -> None:
        self._first_boot and self._open_startup()
        if not (ver := self._pending_ver) or not self.window.can_show_notification:
            return
        self._pending_ver, s = None, self._snapshot
        if s.state != "available" or s.version != ver or self._state.dismissed_update_version == ver:
            return
        self._notified_version, _ = ver, self._close_banner()
        bar = self.banner = self._bar(*self._msg(s))
        btn = self.view_button = qf.PushButton(qf.FluentIcon.DOCUMENT, tr("update.release_notes.view"), bar)
        btn.clicked.connect(lambda: self.show_release_notes(installed=False))
        bar.addWidget(btn)
        bar.closedSignal.connect(lambda b=bar: self._close_banner(target=b))

    def _on_state(self, s: UpdateSnapshot) -> None:
        self._snapshot, ex = s, self._state.cached_release_notes
        self.window.set_update_state(s)
        if s.state == "current" and (ex is None or not ex.pending_first_boot):
            self._put("cached_release_notes", None)
        elif s.version and s.state in ACTIONABLE_UPDATE_STATES:
            boot = bool(ex and ex.version == s.version and ex.pending_first_boot)
            self._note("cached_release_notes", s.version, s.release_notes, s.release_url, s.latest_version, boot)
        self._startup_pending = False if s.state in {"downloading", "applying"} else self._startup_pending
        if s.state != "available" or not s.version:
            self._close_banner(pending=True)
        elif (d := self.window.notes_dialog) and not d.is_installed_mode:
            self._notified_version, _ = s.version, self._close_banner(pending=True)
        elif s.version not in {self._notified_version, self._pending_ver, self._state.dismissed_update_version}:
            self._pending_ver = s.version
            if not self.window.isVisible() or self.window.isMinimized():
                t, sm = self._msg(s)
                self._show_tray(f"{t}\n{sm}", QSystemTrayIcon.MessageIcon.Information, 10000)
            self._flush_pending()

    def show_release_notes(self, *, installed: bool = False) -> None:
        self._startup_pending = False
        if not installed:
            s = self._snapshot
            r = s if s.version else (None if s.state == "current" else self._state.cached_release_notes)
            if r and r.version:
                self._notified_version, lv = r.version, r.latest_version
                self._close_banner(pending=True)
                self._dlg(r.version, r.release_notes, r.release_url, True, state=s.state, latest_version=lv)
            return
        if self.banner is not None:
            self._pending_ver, _ = self._notified_version, self._close_banner()
        if not (cur := get_app_version()) or cur == UNKNOWN_VERSION:
            return
        if (r := self._inst_rec(cur)) is not None:
            c = self._state.cached_release_notes
            if self._first_boot and c and c.pending_first_boot and c.version == cur:
                c.pending_first_boot, self._state.last_seen_version = False, ""
            self._first_boot = False
            self._put("last_seen_version", cur)
            self._dlg(r.version, r.release_notes, r.release_url, True, installed_mode=True)
        else:
            url = f"{REPOSITORY_RELEASES_URL}/tag/v{cur}"
            self._dlg(cur, tr("update.release_notes.loading", version=cur), url, True, installed_mode=True)
            self.updater.fetch_installed_release_notes(cur)

    def _on_err(self, detail: str) -> None:
        self.actions.update_failed()
        self._bar(tr("update.error.title"), tr("update.error.content", detail=detail), err=True)

    def handle_update_action(self) -> None:
        if (st := self.updater.state) == "unsupported":
            open_safe_https_url(REPOSITORY_RELEASES_URL)
        elif st in {"idle", "current", "error"}:
            self.updater.check(notify_errors=True)
        elif st in {"available", "ready"}:
            (self.updater.download if st == "available" else self.actions.install_update)()
