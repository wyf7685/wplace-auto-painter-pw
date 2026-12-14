import math
from typing import override
lazy import contextlib

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtWidgets import QWidget
lazy from PySide6.QtCore import QByteArray, QEvent
lazy from PySide6.QtGui import QEnterEvent, QHideEvent, QMouseEvent, QPainter, QPaintEvent, QShowEvent
lazy from PySide6.QtSvg import QSvgRenderer
lazy from qfluentwidgets import isDarkTheme, qconfig

lazy from app.const import assets
lazy from app.i18n import tr

from .runtime import RuntimeState

COFFEE_STICKER_NAME = "coffee"
_SPARKS: tuple[str, ...] = ("#ff4500", "#ffd635", "#00cc78", "#3690ea", "#b44ac0", "#ff99aa")


def _eyes_svg(state: RuntimeState, *, blink: bool, stroke: str) -> str:
    if state == "error":
        return (
            f'<path d="M21.5 33.5l4.2 4.2m0-4.2l-4.2 4.2M34 33.5l4.2 4.2m0-4.2l-4.2 4.2" '
            f'stroke="{stroke}" stroke-width="2.6" stroke-linecap="round"/>'
        )
    if blink or state == "stopping":
        return f'<path d="M21.5 36h4.6M34 36h4.6" stroke="{stroke}" stroke-width="2.6" stroke-linecap="round"/>'
    if state == "running":
        return (
            f'<path d="M21.2 37l2.5-2.6 2.5 2.6M33.8 37l2.5-2.6 2.5 2.6" '
            f'fill="none" stroke="{stroke}" stroke-width="2.5" stroke-linecap="round"/>'
        )
    return (
        f'<rect x="22" y="33.5" width="4.2" height="5.2" rx="1.5" fill="{stroke}"/>'
        f'<rect x="34" y="33.5" width="4.2" height="5.2" rx="1.5" fill="{stroke}"/>'
        '<rect x="22.8" y="34.2" width="1.6" height="1.6" fill="#fff"/>'
        '<rect x="34.8" y="34.2" width="1.6" height="1.6" fill="#fff"/>'
    )


def build_coffee_sticker_svg(
    state: RuntimeState,
    t: float,
    boop: float,
    *,
    dark: bool,
) -> bytes:
    """Render the `coffee.svg` pixel mascot at animation time `t` for Qt6 SVG Tiny 1.2."""
    speed = {"stopped": 2.4, "running": 8.2, "stopping": 3.8, "error": 14.0}[state]
    bob = math.sin(t * speed) * (2.2 if state == "running" else 1.3)
    dx = math.sin(t * 28.0) * 2.0 if state == "error" else 0.0
    sx = 1.0 + boop * 0.15 * math.sin(boop * math.pi * 2.0)
    sy = 2.0 - sx
    blink = state == "stopped" and (t % 3.4) > 3.24

    outline = "#141820" if dark else "#222630"
    accent = {"stopped": "#b388eb", "running": "#00cc78", "stopping": "#ffa800", "error": "#ff4500"}[state]
    mug = "#ff8585" if state == "error" else ("#c792ea" if dark else "#b388eb")
    shadow_opacity = "0.28" if dark else "0.14"
    halo_opacity = "0.16" if dark else "0.11"
    eyes = _eyes_svg(state, blink=blink, stroke=outline)

    steam_rate = 11.0 if state == "running" else 4.2
    s1 = (t * steam_rate) % 10.0
    s2 = (s1 + 5.0) % 10.0
    op1 = max(0.0, min(0.9, 1.0 - s1 / 10.0))
    op2 = max(0.0, min(0.85, 1.0 - s2 / 10.0))
    steam_c1 = "#00cc78" if state == "running" else accent
    steam_c2 = "#3690ea" if state != "error" else "#ffd635"

    mouth_or_badge = (
        '<path d="M27.5 44.5 Q30 42.5 32.5 44.5" fill="none" '
        f'stroke="{outline}" stroke-width="2.2" stroke-linecap="round"/>'
        if state == "error"
        else '<path d="M27.5 43.2 L30 41.2 L32.5 43.2 L30 46 Z" fill="#ff7aa2"/>'
    )

    fx_parts: list[str] = []
    if state == "running":
        for idx in range(3):
            ang = t * 2.8 + idx * 2.094
            px, py = 32.0 + math.cos(ang) * 25.5, 32.0 + math.sin(ang) * 24.0
            fx_parts.append(
                f'<rect x="{px - 2:.1f}" y="{py - 2:.1f}" width="4.2" height="4.2" rx="1" fill="{_SPARKS[idx]}"/>'
            )
    elif state == "error":
        fx_parts.append(
            '<rect x="46" y="8" width="8" height="8" rx="2" fill="#ff4500"/>'
            '<rect x="48.8" y="10" width="2.4" height="3.6" fill="#fff"/>'
            '<rect x="48.8" y="14.4" width="2.4" height="1.2" fill="#fff"/>'
        )

    if boop > 0.02:
        dist = (1.0 - boop) * 23.0 + 8.0
        for idx, color in enumerate(_SPARKS):
            ang = idx * 1.047 + boop * 1.2
            px, py = 32.0 + math.cos(ang) * dist, 32.0 + math.sin(ang) * dist
            fx_parts.append(
                f'<rect x="{px - 2:.1f}" y="{py - 2:.1f}" width="4" height="4" rx="0.8" '
                f'fill="{color}" fill-opacity="{boop:.2f}"/>'
            )

    fx = "".join(fx_parts)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        f'<circle cx="32" cy="32" r="29" fill="{accent}" fill-opacity="{halo_opacity}"/>'
        f'<ellipse cx="30" cy="54" rx="16" ry="3.2" fill="#181c24" fill-opacity="{shadow_opacity}"/>'
        f'<rect x="{21 - s1 * 0.15:.1f}" y="{19 - s1:.1f}" width="4.4" height="4.4" rx="1.2" '
        f'fill="{steam_c1}" fill-opacity="{op1:.2f}"/>'
        f'<rect x="{31 + s2 * 0.15:.1f}" y="{17.5 - s2:.1f}" width="4" height="4" rx="1.2" '
        f'fill="{steam_c2}" fill-opacity="{op2:.2f}"/>'
        f'<g transform="translate({32 + dx:.2f} {32 + bob:.2f}) scale({sx:.3f} {sy:.3f}) translate(-32 -32)">'
        f'<rect x="43" y="28.5" width="9" height="14" rx="4.5" fill="none" stroke="{outline}" stroke-width="3.4"/>'
        f'<rect x="15" y="24" width="30" height="26.5" rx="6" fill="{mug}" stroke="{outline}" stroke-width="2.8"/>'
        f'<rect x="18" y="22.2" width="24" height="4.6" rx="2.2" fill="#6f4e37" stroke="{outline}" stroke-width="2"/>'
        '<rect x="18.5" y="29.5" width="2.8" height="14" rx="1.4" fill="#fff" fill-opacity=".38"/>'
        '<rect x="18.2" y="38.8" width="3.8" height="2" rx="1" fill="#ff9ebb" fill-opacity=".65"/>'
        '<rect x="38.4" y="38.8" width="3.8" height="2" rx="1" fill="#ff9ebb" fill-opacity=".65"/>'
        f"{eyes}{mouth_or_badge}</g>{fx}</svg>"
    ).encode()


class PixelStickerWidget(QWidget):
    """Animated SVG pixel-coffee mascot backed by `app/assets/stickers/coffee.svg`."""

    booped = Signal()

    def __init__(self, parent: QWidget | None = None, *, size: int = 32) -> None:
        super().__init__(parent)
        self._state: RuntimeState = "stopped"
        self._t = 0.0
        self._boop = 0.0
        self._hovered = False
        self._renderer = QSvgRenderer(self)
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)

        # Verify the canonical SVG asset is present on initialization before switching to live mood frames.
        self._renderer.load(QByteArray(assets.sticker_svg(COFFEE_STICKER_NAME).encode()))

        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tr("sticker.coffee.tooltip"))
        qconfig.themeChanged.connect(self._refresh_theme)
        self.destroyed.connect(self._disconnect_theme)
        self._refresh_svg()

    @property
    def runtime_state(self) -> RuntimeState:
        return self._state

    def set_runtime_state(self, state: RuntimeState) -> None:
        self._state = state
        self._refresh_svg()
        self.update()

    def boop(self) -> None:
        self._boop = 1.0
        self._refresh_svg()
        self.update()
        self.booped.emit()

    def _disconnect_theme(self) -> None:
        with contextlib.suppress(RuntimeError, TypeError):
            qconfig.themeChanged.disconnect(self._refresh_theme)

    def _refresh_theme(self, *_args: object) -> None:
        self._refresh_svg()
        self.update()

    def _refresh_svg(self) -> None:
        payload = build_coffee_sticker_svg(self._state, self._t, self._boop, dark=isDarkTheme())
        self._renderer.load(QByteArray(payload))

    def _tick(self) -> None:
        win = self.window()
        if not self.isVisible() or (win is not None and win.isMinimized()):
            self._timer.stop()
            return
        self._t += 0.04
        if self._boop > 0.0:
            self._boop = max(0.0, self._boop - 0.085)
        self._refresh_svg()
        self.update()

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._timer.isActive():
            self._timer.start()

    @override
    def hideEvent(self, event: QHideEvent) -> None:
        self._timer.stop()
        super().hideEvent(event)

    @override
    def enterEvent(self, event: QEnterEvent) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    @override
    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    @override
    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.boop()
            event.accept()
            return
        super().mousePressEvent(event)

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect())
        if self._hovered:
            rect.adjust(-1.2, -1.2, 1.2, 1.2)
        else:
            rect.adjust(0.5, 0.5, -0.5, -0.5)
        self._renderer.render(painter, rect)
        painter.end()
