import contextlib
from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal, cast, override

import qfluentwidgets as qf
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, Qt, QThread, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent, QColor, QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QSizePolicy, QToolButton, QVBoxLayout, QWidget
from qfluentwidgets import InfoBar
lazy import anyio
lazy from bot7685_ext.wplace import template_dimensions, template_thumbnail_rgba
lazy from bot7685_ext.wplace.consts import ALL_COLORS, ColorName
lazy from PySide6.QtWidgets import QFileDialog, QFormLayout, QListWidgetItem, QMessageBox, QSplitter, QStackedWidget

from app.config import UsersConfig, read_global_document, read_image, read_users_document
from app.const import GLOBAL_CONFIG_FILE, TEMPLATES_DIR, USERS_CONFIG_FILE
from app.i18n import lang, tr
from app.log import logger
from app.schemas import TemplateConfig, validate_area_box

from . import persistence as pm
from .persistence import SaveIntent, SaveRequest, SaveResult, save_session

type Area = tuple[int, int, int, int]
type _Sec = Literal["global", "users"]
type _SaveCb = Callable[[SaveResult], None] | None
_SECS: tuple[_Sec, ...] = ("global", "users")
_MAX_H, K = 200, pm.FieldKind


def _cfg[W: QObject](w: W, **kw: Any) -> W:
    for k, v in kw.items():
        getattr(w, f"set{k}")(*(v if isinstance(v, tuple) else (v,)))
    return w


def _btn(key: str, fn: Callable[[], object] | None = None, *, pri: bool = False, **kw: Any) -> qf.PushButton:
    b = _cfg((qf.PrimaryPushButton if pri else qf.PushButton)(tr(key)), **kw)
    fn is not None and b.clicked.connect(fn)
    return b


def _lbl(t: str = "", p: QWidget | None = None, *, plain: bool = False, hide: bool = False) -> qf.BodyLabel:
    w = _cfg(qf.BodyLabel(t, p), WordWrap=True, Visible=not hide)
    return _cfg(w, TextFormat=Qt.TextFormat.PlainText) if plain else w


def _box[L: QHBoxLayout | QVBoxLayout](lay: L, *items: Any, m: Area | None = (0, 0, 0, 0), sp: int | None = None) -> L:
    _cfg(lay, **({} if m is None else {"ContentsMargins": m}) | ({} if sp is None else {"Spacing": sp}))
    for it in items:
        if it is None:
            lay.addStretch(1)
        elif isinstance(it, tuple):
            lay.addWidget(*it)
        else:
            (lay.addWidget if isinstance(it, QWidget) else lay.addLayout)(it)
    return lay


def _init_dlg[D: qf.MessageBoxBase](dlg: D, w: int) -> D:
    dlg.widget.setMinimumWidth(w)
    dlg.yesButton.setText(tr("area_editor.ok"))
    dlg.cancelButton.setText(tr("area_editor.cancel"))
    return dlg


def _txt(v: pm.RawValue) -> str:
    return "" if v is None else str(v)


def _fill_combo(c: qf.ComboBox, s: pm.FieldSpec, cur: str) -> list[str]:
    ex = () if cur in s.choices else (cur,)
    c.clear()
    c.addItems([*(tr(k) for k in s.choice_labels), *(tr("config.value.unknown", value=x) for x in ex)])
    c.setCurrentIndex((ch := [*s.choices, *ex]).index(cur))
    return ch


def _set_all(attr: str, val: bool, *ws: QWidget) -> None:
    for w in ws:
        getattr(w, attr)(val)


class HelpHintButton(QToolButton):
    def __init__(self, help_key: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.help_key, tip = help_key, tr(help_key)
        s1 = "QToolButton{border:1px solid rgba(128,128,128,.45);border-radius:9px;font-size:11px;font-weight:600;"
        s2 = "background:transparent;padding:0}QToolButton:hover{background:rgba(128,128,128,.16)}"
        _cfg(self, ObjectName=f"helpHint.{help_key}", Text="?", FixedSize=(18, 18), StyleSheet=s1 + s2)
        _cfg(self, Cursor=Qt.CursorShape.PointingHandCursor, FocusPolicy=Qt.FocusPolicy.NoFocus, ToolTip=tip)
        _cfg(self, AccessibleName=tr("config.help.button"), AccessibleDescription=tip)
        self.installEventFilter(qf.ToolTipFilter(self, showDelay=200, position=qf.ToolTipPosition.TOP))


class HelpFieldLabel(QWidget):
    def __init__(self, title_key: str, help_key: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        va = Qt.AlignmentFlag.AlignVCenter
        hint = ((HelpHintButton(help_key, self), 0, va),) if lang.has_translation(help_key) else ()
        _box(QHBoxLayout(self), (qf.BodyLabel(tr(title_key), self), 0, va), *hint, None, sp=6)


class PreferredColorsEditor(QWidget):
    def __init__(self, colors: list[str]) -> None:
        super().__init__()
        self._filter = _cfg(qf.LineEdit(), PlaceholderText=tr("preferred.filter.placeholder"))
        self._filter.textChanged.connect(self._refresh)
        lw = qf.ListWidget
        self._avail, self._sel = lw(), lw()
        for lst, add in ((self._avail, True), (self._sel, False)):
            _cfg(lst, MinimumHeight=160, SelectionMode=lw.SelectionMode.SingleSelection)
            lst.itemDoubleClicked.connect(lambda _=None, a=add: self._move(a))
        _cfg(self._sel, DragDropMode=lw.DragDropMode.InternalMove, DefaultDropAction=Qt.DropAction.MoveAction)
        c1, c2 = qf.ElevatedCardWidget(self), qf.ElevatedCardWidget(self)
        _box(QVBoxLayout(c1), qf.BodyLabel(tr("preferred.available")), self._filter, self._avail, m=(10, 10, 10, 10))
        _box(QVBoxLayout(c2), qf.BodyLabel(tr("preferred.priority")), self._sel, m=(10, 10, 10, 10))
        clr = _btn("preferred.clear", lambda: self._sel.count() and (self._sel.clear(), self._refresh()))
        b1, b2 = _btn("preferred.add", lambda: self._move(True)), _btn("preferred.remove", lambda: self._move(False))
        ops = _box(QVBoxLayout(), None, b1, b2, clr, None, m=None)
        _box(QVBoxLayout(self), qf.BodyLabel(tr("preferred.hint")), _box(QHBoxLayout(), (c1, 1), ops, (c2, 1), m=None))
        for n in dict.fromkeys(str(c).strip() for c in colors):
            n in ALL_COLORS and self._sel.addItem(self._item(n))
        self._refresh()

    def _item(self, name: ColorName) -> QListWidgetItem:
        r, g, b = ALL_COLORS[name]
        (pix := QPixmap(14, 14)).fill(QColor(r, g, b))
        it = QListWidgetItem(QIcon(pix), f"{name}  #{r:02X}{g:02X}{b:02X}")
        it.setData(Qt.ItemDataRole.UserRole, name)
        it.setToolTip(tr("preferred.rgb_tooltip", r=r, g=g, b=b))
        return it

    def colors(self) -> list[str]:
        ns = (str(self._sel.item(i).data(Qt.ItemDataRole.UserRole) or "").strip() for i in range(self._sel.count()))
        return [s for s in dict.fromkeys(ns) if s]

    def _refresh(self) -> None:
        q, chosen = self._filter.text().strip().lower(), set(self.colors())
        self._avail.clear()
        for n, (r, g, b) in ALL_COLORS.items():
            if n not in chosen and (not q or q in n.lower() or q in f"#{r:02x}{g:02x}{b:02x}"):
                self._avail.addItem(self._item(n))

    def _move(self, add: bool) -> None:
        if add:
            it = self._avail.currentItem()
            n = str(it.data(Qt.ItemDataRole.UserRole) or "").strip() if it else ""
            if n in ALL_COLORS and n not in self.colors():
                self._sel.addItem(self._item(n))
                self._sel.setCurrentRow(self._sel.count() - 1)
        elif (r := self._sel.currentRow()) >= 0:
            self._sel.takeItem(r)
            self._sel.count() and self._sel.setCurrentRow(min(r, self._sel.count() - 1))
        self._refresh()


class TemplatePreview(QWidget):
    _ready = Signal(int, object, str)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.toggle = _btn("config.template_preview.expand", Checkable=True)
        self.image = _cfg(_lbl(p=self, plain=True), Alignment=Qt.AlignmentFlag.AlignCenter, MaximumHeight=_MAX_H)
        self.toggle.toggled.connect(self._refresh)
        _box(QVBoxLayout(self), self.toggle, self.image)
        self._path, self._area = cast("Path | None", None), cast("Area | None", None)
        self._generation, self._error, self._running, self._pending = 0, "", False, False
        self._ready.connect(self._display, Qt.ConnectionType.QueuedConnection)
        self._timer = QTimer(self, singleShot=True, interval=150)
        self._timer.timeout.connect(self._load)
        self.toggle.setChecked(True)

    def set_source(self, path: Path | None, area: Area | None, error: str = "") -> None:
        self._path, self._area, self._error = path, area, error
        self._refresh()

    def _refresh(self, exp: bool | None = None) -> None:
        if exp is not None:
            self.toggle.setText(tr("config.template_preview.collapse" if exp else "config.template_preview.expand"))
            self.image.setVisible(exp)
        self._generation, self._pending = self._generation + 1, False
        self._timer.stop()
        _cfg(self.image, MinimumHeight=0).clear()
        if self.toggle.isChecked():
            err = self._error or (tr("config.template_preview.empty") if self._path is None else "")
            self.image.setText(err or tr("config.template_preview.loading"))
            not err and self._timer.start()

    def _load(self) -> None:
        if (path := self._path) is None or self._running:
            self._pending = self._path is not None and self._running
            return
        self._running, gen, area = True, self._generation, self._area

        def job() -> None:
            async def thumb(data: bytes) -> QImage | None:
                w, h, crop = *template_dimensions(data), area
                if crop is not None:
                    if crop[0] >= w or crop[1] >= h:
                        return None
                    crop = (crop[0], crop[1], w := min(crop[2], w - crop[0]), h := min(crop[3], h - crop[1]))
                s = min(320 / w, _MAX_H / h)
                sz = max(1, round(w * s)), max(1, round(h * s))
                px = await template_thumbnail_rgba(data, sz, template_crop=crop)
                return QImage(px, *sz, sz[0] * 4, QImage.Format.Format_RGBA8888).copy()

            try:
                img, key = anyio.run(thumb, read_image(path)), "config.template_preview.outside"
            except Exception as exc:
                img, key = None, f"config.save.template_{'read_failed' if isinstance(exc, OSError) else 'invalid'}"
            with contextlib.suppress(RuntimeError):
                self._ready.emit(gen, img, key)

        QThreadPool.globalInstance().start(job)

    @Slot(int, object, str)
    def _display(self, gen: int, img: QImage | None, err_key: str) -> None:
        self._running, pend, self._pending = False, self._pending, False
        pend and self._load()
        if gen == self._generation:
            if img is None:
                self.image.setText(tr(err_key))
            else:
                _cfg(self.image, MinimumHeight=img.height(), Pixmap=QPixmap.fromImage(img))


class ImageDropLabel(QLabel):
    selection_changed, image_changed, image_requested = Signal(), Signal(str), Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, alignment=Qt.AlignmentFlag.AlignCenter)
        exp = QSizePolicy.Policy.Expanding
        _cfg(self, Text=tr("image_drop.placeholder"), AcceptDrops=True, MouseTracking=True, MinimumSize=(400, 300))
        _cfg(self, FocusPolicy=Qt.FocusPolicy.StrongFocus, SizePolicy=(exp, exp))
        self._style()
        qf.qconfig.themeChanged.connect(self._style)
        self.destroyed.connect(self._unhook)
        self.filepath: str | None = None
        self._pix, self._pan_pos = cast("QPixmap | None", None), cast("QPoint | None", None)
        self._s0 = self._s1 = cast("QPointF | None", None)
        self._scale, self._ox, self._oy, self._panning, self._drawing = 1.0, 0, 0, False, False

    def _unhook(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qf.qconfig.themeChanged.disconnect(self._style)

    def _style(self, *_a: object) -> None:
        dk = qf.isDarkTheme()
        b, fg, bg = ("255,255,255,.3", "white", "255,255,255,.05") if dk else ("0,0,0,.2", "black", "0,0,0,.03")
        s = f"ImageDropLabel{{border:2px dashed rgba({b});border-radius:8px;padding:10px;color:{fg};font-size:16px;"
        self.setStyleSheet(s + f"background:transparent}}ImageDropLabel:hover{{background:rgba({bg})}}")

    def _dsz(self, p: QPixmap) -> tuple[int, int]:
        return max(1, round(p.width() * self._scale)), max(1, round(p.height() * self._scale))

    def _clamp(self, *, center: bool = False) -> None:
        dw, dh = self._dsz(p) if (p := self._pix) else (0, 0)
        self._ox = (w - dw) // 2 if dw <= (w := self.width()) else max(w - dw, min(0 if center else self._ox, 0))
        self._oy = (h - dh) // 2 if dh <= (h := self.height()) else max(h - dh, min(0 if center else self._oy, 0))

    def set_image(self, path: str) -> None:
        ok = not (pix := QPixmap(path)).isNull()
        self.filepath, self._pix = (path, pix) if ok else (None, None)
        self.setText("" if ok else tr("image_drop.invalid_image"))
        if ok:
            self._scale = max(0.1, min(1.0, self.width() / max(1, pix.width()), self.height() / max(1, pix.height())))
            self._clamp(center=True)
        self.set_selection()
        self.image_changed.emit(path if ok else "")

    def _orig(self, pt: QPoint) -> QPointF | None:
        if (p := self._pix) is None or self._scale <= 0:
            return None
        ox, oy = (pt.x() - self._ox) / self._scale, (pt.y() - self._oy) / self._scale
        return QPointF(max(0.0, min(float(p.width()), ox)), max(0.0, min(float(p.height()), oy)))

    def set_selection(self, r: QRect | None = None) -> None:
        if r is not None and self._pix is not None:
            self._s0, self._s1 = QPointF(r.x(), r.y()), QPointF(r.x() + r.width(), r.y() + r.height())
        else:
            self._s0, self._s1, self._drawing = None, None, False
        self.update()

    def selection_rect(self) -> Area | None:
        if self.filepath is None or (p := self._pix) is None or self._s0 is None or self._s1 is None:
            return None
        (x1, x2), (y1, y2) = sorted((self._s0.x(), self._s1.x())), sorted((self._s0.y(), self._s1.y()))
        lf, tp = max(0, min(p.width() - 1, int(x1))), max(0, min(p.height() - 1, int(y1)))
        return lf, tp, max(lf + 1, min(p.width(), round(x2))) - lf, max(tp + 1, min(p.height(), round(y2))) - tp

    @override
    def event(self, e: QEvent) -> bool:
        t, et, ev, mb = e.type(), QEvent.Type, cast("Any", e), Qt.MouseButton
        if t in {et.Paint, et.Resize}:
            ok = super().event(e)
            if t == et.Resize:
                self._clamp()
            elif (p := self._pix) is not None:
                pt, s, ox, oy = QPainter(self), self._scale, self._ox, self._oy
                pt.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, s < 1.0)
                pt.drawPixmap(QRect(ox, oy, *self._dsz(p)), p)
                if self._s0 is not None and self._s1 is not None:
                    x1, x2 = sorted((round(self._s0.x() * s) + ox, round(self._s1.x() * s) + ox))
                    y1, y2 = sorted((round(self._s0.y() * s) + oy, round(self._s1.y() * s) + oy))
                    pt.setPen(c := qf.themeColor())
                    pt.setBrush(QColor(c.red(), c.green(), c.blue(), 50))
                    pt.drawRect(x1, y1, x2 - x1, y2 - y1)
                pt.end()
            return ok
        if t == et.DragEnter and ev.mimeData().hasUrls():
            ev.acceptProposedAction()
        elif t == et.Drop and (u := ev.mimeData().urls()) and Path(p := u[0].toLocalFile()).is_file():
            self.set_image(p)
        elif t == et.MouseButtonPress and self._pix is None and ev.button() == mb.LeftButton:
            self.image_requested.emit()
            ev.accept()
        elif t == et.MouseButtonPress and self._pix is not None and ev.button() == mb.RightButton:
            self._panning, self._pan_pos = True, ev.pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif t == et.MouseButtonPress and self._pix is not None and ev.button() == mb.LeftButton:
            self._s0 = self._s1 = self._orig(ev.pos())
            self._drawing = self._s0 is not None
            self.update()
        elif t == et.MouseMove and (self._panning or self._drawing):
            if self._panning and self._pan_pos is not None:
                d = ev.pos() - self._pan_pos
                self._ox, self._oy, self._pan_pos = self._ox + d.x(), self._oy + d.y(), ev.pos()
                self._clamp()
            else:
                self._s1 = self._orig(ev.pos())
            self.update()
        elif t == et.MouseButtonRelease and ev.button() == mb.LeftButton and self._drawing:
            self._s1, self._drawing = self._orig(ev.pos()), False
            self.update()
            self.selection_changed.emit()
        elif t == et.MouseButtonRelease and ev.button() == mb.RightButton and self._panning:
            self._panning, self._pan_pos = False, None
            self.unsetCursor()
        elif t == et.Wheel and self._pix is not None and (dy := ev.angleDelta().y()):
            if abs((ns := max(0.1, min(8.0, self._scale * (1.1 if dy > 0 else 1 / 1.1)))) - self._scale) >= 1e-6:
                orig, self._scale = self._orig(anc := ev.position().toPoint()), ns
                if orig is not None:
                    self._ox, self._oy = round(anc.x() - orig.x() * ns), round(anc.y() - orig.y() * ns)
                self._clamp()
                self.update()
        else:
            return super().event(e)
        return True


class AreaEditorDialog(qf.MessageBoxBase):
    def __init__(self, parent: QWidget | None = None, *, image_path: str | None, selected_area: Area | None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("area_editor.title"))
        self.result_area, self.result_image_path, self._dirty, self._init = selected_area, image_path, False, True
        self._image_label = img = ImageDropLabel()
        img.selection_changed.connect(lambda: setattr(self, "_dirty", True))
        img.image_changed.connect(lambda p: self._set(None, img=p))
        img.image_requested.connect(self._pick)
        va, br = Qt.AlignmentFlag.AlignVCenter, _btn("area_editor.browse", self._pick)
        tools = _box(QHBoxLayout(), qf.BodyLabel(tr("area_editor.hint"), self), None, br, m=(0, 10, 0, 10))
        for k, fn in (
            ("use_current_selection", lambda: self._set(img.selection_rect())),
            ("clear_selection", lambda: self._set(None, clear=True)),
        ):
            _box(tools, _btn(f"area_editor.{k}", fn), (HelpHintButton(f"area_editor.help.{k}", self), 0, va), m=None)
        _box(self.viewLayout, qf.SubtitleLabel(tr("area_editor.title"), self), tools, (img, 1), m=None)
        _init_dlg(self, 800)
        if image_path and Path(image_path).is_file():
            img.set_image(image_path)
        if img.filepath is None:
            self.result_image_path = self.result_area = None
        elif selected_area is not None:
            img.set_selection(QRect(*selected_area))
        self._init = False

    def _pick(self) -> None:
        t, flt = tr("area_editor.select_template_image"), tr("area_editor.image_filter")
        if p := QFileDialog.getOpenFileName(self, t, "", flt)[0]:
            self._image_label.set_image(p)

    def _set(self, area: Area | None, *, clear: bool = False, img: str | None = None) -> None:
        if img is not None and self._init:
            return
        self.result_image_path = img or None if img is not None else self.result_image_path
        self.result_area, self._dirty = area, True
        clear and self._image_label.set_selection()

    def validate(self) -> bool:
        if self._image_label.filepath:
            self.result_image_path = self._image_label.filepath
            self.result_area = self._image_label.selection_rect() if self._dirty else self.result_area
        if self.result_image_path and Path(self.result_image_path).is_file():
            return True
        t, m = tr("area_editor.warning.title"), tr("area_editor.warning.choose_image")
        InfoBar.warning(t, m, position=qf.InfoBarPosition.TOP, duration=3000, parent=self)
        return False


class FieldAdapter(QWidget):
    changed, action_requested = Signal(object), Signal()
    action_button: qf.PushButton | None = None
    summary: qf.BodyLabel | None = None
    control: QWidget

    def __init__(self, spec: pm.FieldSpec, parent: QWidget | None = None, *, _custom: bool = False) -> None:
        super().__init__(parent)
        self.spec, self._raw, self._loading = spec, ([] if spec.kind == K.COLORS else None), False
        self._choices: list[str] = []
        if _custom:
            return
        ctrl: QWidget
        if spec.kind == K.COLORS:
            self.summary, self.action_button = _lbl(), _btn("config.colors.edit", self._edit_colors)
            ctrl = self.action_button
            _box(QHBoxLayout(self), (self.summary, 1), ctrl)
        else:
            if spec.kind == K.BOOL:
                (ctrl := qf.CheckBox()).toggled.connect(self.publish)
            elif spec.kind == K.ENUM:
                cmb = qf.ComboBox()
                cmb.currentIndexChanged.connect(
                    lambda i: 0 <= i < len(self._choices) and self.publish(self._choices[i])
                )
                ctrl = cmb
            elif spec.kind == K.MULTILINE:
                (te := _cfg(qf.TextEdit(), FixedHeight=72)).textChanged.connect(lambda: self.publish(te.toPlainText()))
                ctrl = te
            else:
                le = _cfg(qf.LineEdit(), ReadOnly=spec.kind == K.SOURCE)
                le.textChanged.connect(lambda: self.publish(le.text()))
                ctrl = le
            ctrl.setObjectName("configField." + ".".join(spec.path))
            if isinstance(ctrl, qf.LineEdit | qf.TextEdit) and lang.has_translation(spec.placeholder_key):
                ctrl.setPlaceholderText(tr(spec.placeholder_key))
            row = _box(QHBoxLayout(self), (ctrl, 1))
            if spec.kind in {K.SOURCE, K.AREA}:
                k = "config.template_source.browse" if spec.kind == K.SOURCE else "config.selected_area.edit"
                self.action_button = _btn(k, self.action_requested.emit)
                row.addWidget(self.action_button)
            if spec.kind == K.SOURCE and isinstance(ctrl, qf.LineEdit):
                self.clear_button = _btn("config.template_source.clear", ctrl.clear, Enabled=False)
                ctrl.textChanged.connect(lambda t: self.clear_button.setEnabled(bool(t)))
                row.addWidget(self.clear_button)
        self.control = ctrl
        self.setFocusProxy(ctrl)

    def _edit_colors(self) -> None:
        ed = PreferredColorsEditor([x for x in v if isinstance(x, str)] if isinstance(v := self.value(), list) else [])
        dlg = _init_dlg(qf.MessageBoxBase(self.window()), 660)
        _box(dlg.viewLayout, qf.BodyLabel(tr(self.spec.label_key)), ed, m=None)
        if dlg.exec() == int(dlg.DialogCode.Accepted):
            self.set_value(cast("pm.RawValue", ed.colors()))
            self.changed.emit(self.value())
        dlg.deleteLater()

    def value(self) -> pm.RawValue:
        return deepcopy(self._raw)

    def focus_target(self, _path: pm.FieldPath, /) -> QWidget:
        return self.control

    def set_value(self, value: pm.RawValue) -> None:
        self._loading, self._raw = True, deepcopy(value)
        try:
            self._apply(value)
        finally:
            self._loading = False

    def _apply(self, value: pm.RawValue) -> None:
        if self.summary is not None:
            auto, inv = tr("config.colors.automatic"), tr("config.value.invalid")
            self.summary.setText((", ".join(_txt(x) for x in value) or auto) if isinstance(value, list) else inv)
        elif isinstance(c := self.control, qf.CheckBox):
            _cfg(c, Checked=value is True, Text="" if isinstance(value, bool) else tr("config.value.invalid"))
        elif isinstance(c, qf.ComboBox):
            self._choices = _fill_combo(c, self.spec, _txt(value))
        elif isinstance(c, qf.TextEdit):
            c.setPlainText(_txt(value))
        elif isinstance(c, qf.LineEdit):
            c.setText(_txt(value))

    def publish(self, value: pm.RawValue) -> None:
        if not self._loading:
            self._raw = deepcopy(value)
            self.changed.emit(self.value())


class PurchaseAdapter(FieldAdapter):
    def __init__(self, spec: pm.FieldSpec, parent: QWidget | None = None) -> None:
        super().__init__(spec, parent, _custom=True)
        self.control = self.mode = _cfg(qf.ComboBox(), ObjectName="configField.auto_purchase")
        self.target, self.retain = qf.LineEdit(), qf.LineEdit()
        fl = _cfg(QFormLayout(self), ContentsMargins=(0, 0, 0, 0))
        fl.addRow(self.mode)
        lbs: list[HelpFieldLabel] = []
        for n, c in (("target_max", self.target), ("retain_droplets", self.retain)):
            lang.has_translation(pk := spec.text_key("placeholder", n)) and c.setPlaceholderText(tr(pk))
            lbs.append(lb := HelpFieldLabel(spec.text_key("label", n), spec.text_key("help", n), self))
            fl.addRow(lb, c)
            c.textChanged.connect(self._sync)
        self.target_label, self.retain_label, self._choices = lbs[0], lbs[1], list(spec.choices)
        self.mode.addItems([tr(k) for k in spec.choice_labels])
        self.mode.currentIndexChanged.connect(self._sync)
        self.setFocusProxy(self.mode)

    @override
    def focus_target(self, path: pm.FieldPath, /) -> QWidget:
        w = self.target if path == ("target_max",) else (self.retain if path == ("retain_droplets",) else self.mode)
        return w if not w.isHidden() else self.mode

    @override
    def _apply(self, value: pm.RawValue) -> None:
        d = value if isinstance(value, dict) else {}
        self._choices = _fill_combo(self.mode, self.spec, ch := _txt(d.get("type", "none")))
        self.target.setText(_txt(d.get("target_max", "")))
        self.retain.setText(_txt(d.get("retain_droplets", "0")))
        self._vis(ch)

    def _vis(self, ch: str) -> None:
        _set_all("setVisible", ch == "max_charges", self.target_label, self.target)
        _set_all("setVisible", ch in {"max_charges", "charges"}, self.retain_label, self.retain)

    def _sync(self) -> None:
        if not self._loading and 0 <= (i := self.mode.currentIndex()) < len(self._choices):
            self._vis(ch := self._choices[i])
            self.publish({"type": ch, "target_max": self.target.text(), "retain_droplets": self.retain.text()})


class ConfigForm(QWidget):
    field_changed, action_requested = Signal(object, object), Signal(object)

    def __init__(self, groups: Mapping[pm.FieldGroup, tuple[pm.FieldSpec, ...]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.adapters: dict[pm.FieldPath, FieldAdapter] = {}
        self._group_layouts: dict[pm.FieldGroup, QFormLayout] = {}
        self._errors: dict[pm.FieldPath, qf.BodyLabel] = {}
        self._ctrl_paths: dict[QObject, pm.FieldPath] = {}
        self._loading = False
        self.scroll_area = sa = _cfg(qf.SmoothScrollArea(self), WidgetResizable=True)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sa.setStyleSheet("QScrollArea{background:transparent;border:none}")
        _box(QVBoxLayout(self), sa)
        host = _cfg(QWidget(), ObjectName="configFormHost", StyleSheet="QWidget#configFormHost{background:transparent}")
        col, gp = _box(QVBoxLayout(host), m=(4, 4, 12, 4), sp=12), QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        for grp, specs in groups.items():
            card = qf.SimpleCardWidget(host)
            fl = _cfg(QFormLayout(), ContentsMargins=(0,) * 4, Spacing=8, FieldGrowthPolicy=gp)
            self._group_layouts[grp] = fl
            _box(QVBoxLayout(card), qf.StrongBodyLabel(tr("config.group." + grp)), fl, m=(16, 14, 16, 14))
            col.addWidget(card)
            for s in specs:
                lbl, err = HelpFieldLabel(s.label_key, s.help_key, host), _lbl(plain=True, hide=True)
                adp = PurchaseAdapter(s, host) if s.kind == K.PURCHASE else FieldAdapter(s, host)
                for r in (
                    ((lbl,), (adp,), (err,)) if s.kind in {K.MULTILINE, K.PURCHASE, K.COLORS} else ((lbl, adp), (err,))
                ):
                    fl.addRow(*r)
                self.adapters[s.path], self._errors[s.path], self._ctrl_paths[adp.control] = adp, err, s.path
                adp.changed.connect(lambda v, p=s.path: self._changed(p, v))
                adp.action_requested.connect(lambda p=s.path: self.action_requested.emit(p))
                adp.control.installEventFilter(self)
        col.addStretch()
        sa.setWidget(host)

    def bind(self, values: Mapping[pm.FieldPath, pm.RawValue]) -> None:
        self._loading = True
        try:
            for p, adp in self.adapters.items():
                adp.set_value(values[p])
            self.show_issues(())
        finally:
            self._loading = False

    def value(self, path: pm.FieldPath) -> pm.RawValue:
        return self.adapters[path].value()

    def set_value(self, path: pm.FieldPath, value: pm.RawValue) -> None:
        if (adp := self.adapters[path]).value() != value:
            adp.set_value(value)
            self._changed(path, value)

    def _changed(self, path: pm.FieldPath, value: pm.RawValue) -> None:
        if not self._loading:
            self._errors[path].setVisible(False)
            self.field_changed.emit(path, value)

    def _ap(self, path: pm.FieldPath) -> pm.FieldPath | None:
        return next((r for r in self.adapters if path[: len(r)] == r), None)

    def show_issues(self, issues: tuple[pm.ValidationIssue, ...]) -> None:
        g: dict[pm.FieldPath, list[str]] = {}
        for i in issues:
            (p := self._ap(i.path)) is not None and g.setdefault(p, []).append(i.message)
        for p, err in self._errors.items():
            _cfg(err, Text="\n".join(m), Visible=True) if (m := g.get(p)) else err.setVisible(False)

    def focus_field(self, path: pm.FieldPath) -> None:
        if (ap := self._ap(path)) is None:
            self.scroll_area.verticalScrollBar().setValue(0)
            return
        adp, err, vis = self.adapters[ap], self._errors[ap], self.scroll_area.ensureWidgetVisible
        ctrl = adp.focus_target(path[len(ap) :])
        QTimer.singleShot(0, self, lambda: (vis(adp), err.isVisible() and vis(err), ctrl.setFocus()))

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.FocusOut and not self._loading and (p := self._ctrl_paths.get(watched)):
            try:
                self.adapters[p].spec.to_config(self.adapters[p].value())
            except ValueError, TypeError:
                _cfg(self._errors[p], Text=tr("config.field.invalid_input"), Visible=True)
        return super().eventFilter(watched, event)


class UserDetailCard(ConfigForm):
    def __init__(self, templates_dir: Path, parent: QWidget | None = None) -> None:
        super().__init__(pm.USER_FIELD_GROUPS, parent)
        self._dir, self._file_id, self.preview = templates_dir, "", TemplatePreview(self)
        self._group_layouts[pm.FieldGroup.TEMPLATE].addRow(self.preview)
        self.field_changed.connect(self._on_field)
        self.action_requested.connect(self._on_action)

    @override
    def bind(self, values: Mapping[pm.FieldPath, pm.RawValue]) -> None:
        self._file_id = raw if isinstance(raw := values.get(("template", "file_id")), str) else ""
        super().bind(values)
        self._refresh_preview()

    def _img_path(self) -> Path | None:
        if src := str(self.value(("_template_source",)) or "").strip():
            return Path(src)
        with contextlib.suppress(ValueError):
            return self._dir / f"{TemplateConfig.validate_file_id(self._file_id)}.png" if self._file_id else None
        return None

    def _area(self) -> Area | None:
        adp = self.adapters[("selected_area",)]
        return cast("Area", tuple(v)) if isinstance(v := adp.spec.to_config(adp.value()), list) else None

    def _on_field(self, path: pm.FieldPath, value: pm.RawValue) -> None:
        if path in {("_template_source",), ("selected_area",)}:
            alias = str(self.value(("template", "alias")) or "").strip()
            if path == ("_template_source",) and not alias and (s := str(value or "").strip()):
                self.set_value(("template", "alias"), Path(s).stem)
            self._refresh_preview()

    def _refresh_preview(self) -> None:
        step = "config.validation.selected_area_format"
        try:
            area = self._area()
            step = "config.template_preview.invalid_area"
            area is not None and validate_area_box(area)
        except ValueError, TypeError:
            self.preview.set_source(None, None, tr(step))
            return
        self.preview.set_source(self._img_path(), area)

    def _on_action(self, path: pm.FieldPath) -> None:
        if path == ("_template_source",):
            t, flt = tr("config.template_dialog.title"), tr("config.template_dialog.filter")
            if fp := QFileDialog.getOpenFileName(self, t, "", flt)[0]:
                self.set_value(("_template_source",), fp)
            return
        try:
            area = self._area()
        except ValueError, TypeError:
            t, msg = tr("config.selected_area.title"), tr("config.validation.selected_area_format")
            InfoBar.warning(t, msg, position=qf.InfoBarPosition.TOP_RIGHT, duration=5000, parent=self)
            return
        img = str(p) if (p := self._img_path()) is not None and p.is_file() else None
        dlg = AreaEditorDialog(self.window(), image_path=img, selected_area=area)
        if dlg.exec() == int(dlg.DialogCode.Accepted):
            self.set_value(("selected_area",), "" if dlg.result_area is None else ",".join(map(str, dlg.result_area)))
            if dlg.result_image_path and dlg.result_image_path != img:
                self.set_value(("_template_source",), dlg.result_image_path)
        dlg.deleteLater()


class _Worker(QThread):
    def __init__(self, parent: QWidget, fn: Callable[[], None], done: Callable[[], None]) -> None:
        super().__init__(parent)
        self._fn, self.done = fn, done

    @override
    def run(self) -> None:
        self._fn()


class ConfigEditorWidget(QWidget):
    config_saved, save_finished = Signal(), Signal(object)
    is_saving = property(lambda self: self._thread is not None)

    def __init__(
        self, *, global_file: Path | None = None, users_file: Path | None = None, templates_dir: Path | None = None
    ) -> None:
        super().__init__()
        self.global_file, self.users_file = global_file or GLOBAL_CONFIG_FILE, users_file or USERS_CONFIG_FILE
        self.templates_dir, self.session = templates_dir or TEMPLATES_DIR, pm.ConfigEditSession({"users": []})
        self._thread: _Worker | None = None
        self._issues: tuple[pm.ValidationIssue, ...] = ()
        self._load_errors: dict[_Sec, str] = {}
        self._runtime_active, self._sync_pending, self._issue_idx = False, False, 0
        self.title_label, self.status_label = qf.SubtitleLabel(tr("config.title")), qf.BodyLabel()
        self.save_global_button, self.reload_global_button, self.save_users_button, self.reload_users_button = bs = (
            _btn("config.save.global", lambda: self.request_save(scope="global")),
            _btn("config.reload.global", lambda: self.reload_from_disk("global")),
            _btn("config.save.users", lambda: self.request_save(scope="users")),
            _btn("config.reload.users", lambda: self.reload_from_disk("users")),
        )
        hdr = _box(QHBoxLayout(), self.title_label, None, self.status_label, *bs, m=None)
        self.runtime_hint, self.error_summary = _lbl(tr("config.runtime.account_locked"), hide=True), _lbl(plain=True)
        self.error_button = _btn("config.errors.next", lambda: self.focus_issue())
        self.editing_host = QSplitter(Qt.Orientation.Horizontal, childrenCollapsible=False)
        self.global_button, self.users_list = _btn("config.global.title", self.select_globals), (ul := qf.ListWidget())
        ul.currentRowChanged.connect(lambda r: 0 <= r < len(u := self.session.users) and self.select_user(u[r].key))
        self.add_user_btn = _btn("config.user.add", lambda: self.select_user(self.session.add_user().key), pri=True)
        self.remove_user_btn = _btn("config.user.remove", self._remove_user)
        nav_w = (self.global_button, qf.BodyLabel(tr("config.users.title")), (ul, 1))
        nav_box = QWidget(minimumWidth=170)
        _box(QVBoxLayout(nav_box), *nav_w, self.add_user_btn, self.remove_user_btn, m=(0, 0, 8, 0))
        self.global_form, udc = ConfigForm(pm.GLOBAL_FIELD_GROUPS), UserDetailCard(self.templates_dir)
        self.user_detail_card = udc
        self.global_form.field_changed.connect(lambda p, v: self._field_changed(None, p, v))
        udc.field_changed.connect(lambda p, v: self._field_changed(self.session.selected_key, p, v, True))
        self.details = QStackedWidget()
        self.details.addWidget(self.global_form)
        self.details.addWidget(udc)
        for i, (w, st) in enumerate(((nav_box, 1), (self.details, 4))):
            self.editing_host.addWidget(w)
            self.editing_host.setStretchFactor(i, st)
        _box(QVBoxLayout(self), hdr, self.runtime_hint, self.error_summary, self.error_button, (self.editing_host, 1))
        self._start_load(_SECS, startup=True)
        (app := QApplication.instance()) and app.aboutToQuit.connect(self.finish_pending_save)

    def _ask_yes(self, title_k: str, body_k: str, **kw: object) -> bool:
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        return QMessageBox.question(self, tr(title_k), tr(body_k, **kw), yes | no, no) == yes

    def _spawn(self, work: Callable[[], None], done: Callable[[], None]) -> None:
        self.editing_host.setEnabled(False)
        self._thread = w = _Worker(self, work, done)
        w.finished.connect(self.finish_pending_save)
        self._refresh_status()
        w.start()

    def reload_from_disk(self, sec: _Sec) -> None:
        dirty = self.session.has_global_changes() if sec == "global" else self.session.has_users_changes()
        if not self.is_saving and (not dirty or self._ask_yes(f"config.reload.{sec}", f"config.reload.confirm.{sec}")):
            self._start_load((sec,), startup=False)

    def _start_load(self, secs: tuple[_Sec, ...], *, startup: bool) -> None:
        docs: dict[_Sec, dict[str, pm.RawValue]] = {}
        gf, uf, td = self.global_file, self.users_file, self.templates_dir

        def work() -> None:
            for s in secs:
                try:
                    if s == "global":
                        docs[s] = read_global_document(gf)
                    else:
                        d = read_users_document(uf, td, startup=startup)
                        us = d.setdefault("users", [])
                        if not isinstance(us, list) or any(not isinstance(u, dict) for u in us):
                            raise ValueError("Configuration users must be an array of objects")
                        docs[s] = d
                except Exception:
                    logger.exception("Failed to read GUI configuration; section={}", s)

        def done() -> None:
            for s in secs:
                if (doc := docs.get(s)) is None:
                    self._load_errors[s] = tr("config.load.read_failed", path=gf if s == "global" else uf)
                else:
                    self._load_errors.pop(s, None)
                    self.session.replace_globals(doc) if s == "global" else self.session.replace_users(doc)
                    s == "global" and self.global_form.bind(self.session.globals)
            self._prune_issues(tuple(docs))
            if not startup and "users" not in docs:
                self._sync_view()
            else:
                self._select(self.session.selected_key if "users" not in self._load_errors else None)

        self._spawn(work, done)

    def _prune_issues(self, secs: tuple[_Sec, ...]) -> None:
        self._issues = tuple(i for i in self._issues if i.path and ("users" if i.user_key else "global") not in secs)
        self._issue_idx = 0

    def _sync_view(self) -> None:
        self._refresh_users()
        f = self.user_detail_card if (k := self.session.selected_key) else self.global_form
        f.show_issues(tuple(i for i in self._issues if i.user_key == k))
        self._refresh_status()

    def _refresh_users(self) -> None:
        ul, us, nm = self.users_list, self.session.users, tr("config.user.unnamed")
        ul.blockSignals(True)
        try:
            ul.clear()
            bad = {i.user_key for i in self._issues}
            ul.addItems([f"{'! ' if u.key in bad else ''}{u.fields[('identifier',)] or nm}" for u in us])
            ul.setCurrentRow(next((r for r, u in enumerate(us) if u.key == self.session.selected_key), -1))
        finally:
            ul.blockSignals(False)

    def _select(self, key: str | None) -> None:
        self.session.selected_key = key
        form = self.global_form if key is None else self.user_detail_card
        form.bind(self.session.globals if key is None else self.session.get_user(key).fields)
        self.details.setCurrentWidget(form)
        self._sync_view()

    def select_globals(self) -> None:
        self._select(None)

    def select_user(self, key: str) -> None:
        self._select(key)

    def _field_changed(self, key: str | None, path: pm.FieldPath, value: pm.RawValue, user: bool = False) -> None:
        if user and key is None:
            return
        if user and self._runtime_active and key is not None and path[0] in {"identifier", "credentials"}:
            self.user_detail_card.adapters[path].set_value(self.session.get_user(key).fields[path])
            return
        prev = self.session.get_user(key).fields[path] if self._issues and key and path == ("auto_purchase",) else None
        self.session.set_value(key, path, value)
        if not self._issues:
            path == ("identifier",) and self._refresh_users()
            self._refresh_status()
            return
        p0, p1 = (prev, value) if isinstance(prev, dict) and isinstance(value, dict) else ({}, {})
        ch = ("retain_droplets", "target_max")[: 2 if (m := p1.get("type")) == "max_charges" else int(m == "charges")]
        kp, iss = {(k,) for k in ch if p0.get(k) == p1.get(k)}, self._issues
        self._issues = tuple(i for i in iss if i.user_key != key or i.path[: len(path)] != path or i.path[1:] in kp)
        path == ("identifier",) and self._recheck_dups()
        self._sync_view()

    def _recheck_dups(self) -> None:
        if any(i.code == "identifier_duplicate" for i in self._issues):
            kept = tuple(i for i in self._issues if i.code != "identifier_duplicate")
            self._issues, self._issue_idx = kept + pm.duplicate_identifier_issues(self.session), 0

    def _remove_user(self) -> None:
        if (k := self.session.selected_key) is None:
            return
        t, c = "config.user.remove_confirm.title", "config.user.remove_confirm.content"
        if not self._ask_yes(t, c, identifier=self.session.get_user(k).fields[("identifier",)]):
            return
        self.session.remove_user(k)
        self._issues = tuple(i for i in self._issues if i.user_key != k)
        self._recheck_dups()
        self._select(self.session.selected_key)

    def has_unsaved_changes(self) -> bool:
        return self.session.has_unsaved_changes()

    def _bar(self, kind: str, title_k: str, text: str, duration: int = 3000) -> None:
        kw = {"orient": Qt.Orientation.Horizontal, "isClosable": True, "position": qf.InfoBarPosition.TOP_RIGHT}
        getattr(InfoBar, kind)(tr(title_k), text, **kw, duration=duration, parent=self)

    def set_runtime_active(self, active: bool) -> None:
        if self._runtime_active != active:
            self._runtime_active, self._sync_pending = active, not active
            self.runtime_hint.setVisible(active)
            for p, adp in self.user_detail_card.adapters.items():
                if p[0] in {"identifier", "credentials"}:
                    cast("qf.LineEdit | qf.TextEdit", adp.control).setReadOnly(active)
            self._refresh_status()

    def _refresh_status(self) -> None:
        sav = self.is_saving
        if self._sync_pending and not sav:
            self._sync_pending = False
            self.session.sync_credentials(UsersConfig.committed_credentials(self.users_file))
            if self.session.selected_key is not None:
                cur = self.session.get_user(self.session.selected_key).fields
                for n in ("token", "cf_clearance"):
                    self.user_detail_card.adapters[("credentials", n)].set_value(cur[("credentials", n)])
        g_ok, u_ok = "global" not in self._load_errors, "users" not in self._load_errors
        _set_all("setEnabled", g_ok, self.global_form, self.global_button)
        _set_all("setEnabled", u_ok, self.users_list, self.user_detail_card)
        _set_all("setEnabled", ed := not self._runtime_active and u_ok, self.add_user_btn)
        _set_all("setEnabled", ed and self.session.selected_key is not None, self.remove_user_btn)
        _set_all("setEnabled", not sav and g_ok, self.save_global_button)
        _set_all("setEnabled", not sav and u_ok, self.save_users_button)
        _set_all("setEnabled", not sav, self.reload_global_button, self.reload_users_button, self.error_button)
        st = "saving" if sav else ("modified" if self.has_unsaved_changes() else "saved")
        self.status_label.setText(tr(f"config.status.{st}"))
        msgs = list(self._load_errors.values())
        if self._issues:
            roots = dict.fromkeys(i.message for i in self._issues if not i.path)
            msgs.append(tr("config.errors.count", count=len(self._issues)) + ("\n" + "\n".join(roots) if roots else ""))
        _cfg(self.error_summary, Text="\n".join(msgs), Visible=bool(msgs))
        self.error_button.setVisible(bool(self._issues))

    def focus_issue(self, issue: pm.ValidationIssue | None = None) -> None:
        if (it := issue or (self._issues[self._issue_idx % len(self._issues)] if self._issues else None)) is None:
            return
        self._select(it.user_key)
        (self.global_form if it.user_key is None else self.user_detail_card).focus_field(it.path)
        if it in self._issues:
            self._issue_idx = self._issues.index(it) + 1

    def focus_save_error(self, result: SaveResult) -> None:
        result.issues and self.focus_issue(result.issues[0])

    def request_save(self, callback: _SaveCb = None, *, show_message: bool = True, scope: SaveIntent = "all") -> None:
        def emit(res: SaveResult) -> None:
            self.save_finished.emit(res)
            callback and callback(res)

        req = SaveRequest.resolve(self.session, scope, runtime_active=self._runtime_active)
        load_err = next((self._load_errors[k] for k in req.check if k in self._load_errors), None)
        if err := (tr("config.save.busy") if self.is_saving else load_err):
            show_message and self._bar("error", "config.save.failed.title", err, -1)
            emit(SaveResult((pm.ValidationIssue(None, (), err),)))
            return
        snap, gf, uf, td = self.session.snapshot(req.check), self.global_file, self.users_file, self.templates_dir
        res = SaveResult((pm.ValidationIssue(None, (), tr("config.save.unexpected_failure")),))

        def work() -> None:
            nonlocal res
            try:
                res = save_session(snap, global_file=gf, users_file=uf, templates_dir=td, request=req)
            except Exception:
                logger.exception("Unexpected configuration save failure; scope={}", req.intent)

        def done() -> None:
            sc = res.saved_scopes
            if "global" in sc:
                self.session.accept_saved_globals(snap)
                self.global_form.bind(self.session.globals)
            if "users" in sc:
                self.session.accept_saved_users(snap)
                if self.session.selected_key is not None:
                    self.user_detail_card.bind(self.session.get_user(self.session.selected_key).fields)
            self._prune_issues(req.check)
            self._issues = res.issues + self._issues
            self._sync_view()
            sc and self.config_saved.emit()
            if show_message and res.success and sc:
                ps = ", ".join(str(gf if s == "global" else uf) for s in _SECS if s in sc)
                self._bar("success", "config.save.success.title", tr("config.save.success.content", path=ps))
                if "global" in sc and self.session.globals[("language",)] != lang.get_language():
                    c = tr("config.language.change_pending.content")
                    self._bar("info", "config.language.change_pending.title", c)
            elif show_message and not res.success:
                self._bar("error", "config.save.failed.title", res.error or "", -1)
                self.focus_save_error(res)
            emit(res)

        self._spawn(work, done)

    def finish_pending_save(self) -> None:
        if (w := self._thread) is not None:
            w.wait()
            self._thread = None
            w.deleteLater()
            self.editing_host.setEnabled(True)
            w.done()

    @override
    def closeEvent(self, e: QCloseEvent) -> None:
        e.ignore() if self.is_saving else super().closeEvent(e)
