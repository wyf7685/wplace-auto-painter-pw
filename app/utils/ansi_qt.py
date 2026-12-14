"""ANSI SGR -> QTextCharFormat converter for Qt text widgets."""

import re
lazy from collections.abc import Iterable, Iterator
lazy from typing import Final

from PySide6.QtGui import QColor, QTextCharFormat

_SGR_RE: Final = re.compile(r"(\x1b\[[0-9;]*m)")

# Windows Terminal default 16-colour palette (indices 0-7 normal, 8-15 bright).
_PALETTE: Final[tuple[QColor, ...]] = (
    QColor(0x0C, 0x0C, 0x0C),
    QColor(0xC5, 0x0F, 0x1F),
    QColor(0x13, 0xA1, 0x0E),
    QColor(0xC1, 0x9C, 0x00),
    QColor(0x00, 0x37, 0xDA),
    QColor(0x88, 0x17, 0x98),
    QColor(0x3A, 0x96, 0xDD),
    QColor(0xCC, 0xCC, 0xCC),
    QColor(0x76, 0x76, 0x76),
    QColor(0xE7, 0x48, 0x56),
    QColor(0x16, 0xC6, 0x0C),
    QColor(0xF9, 0xF1, 0xA5),
    QColor(0x3B, 0x78, 0xFF),
    QColor(0xB4, 0x00, 0x9E),
    QColor(0x61, 0xD6, 0xD6),
    QColor(0xF2, 0xF2, 0xF2),
)

DEFAULT_FG: Final = QColor(0xF2, 0xF2, 0xF2)
LOG_BG: Final = QColor(0x1E, 0x1E, 0x1E)


def _base_fmt() -> QTextCharFormat:
    fmt = QTextCharFormat()
    fmt.setForeground(DEFAULT_FG)
    return fmt


def _palette_256(n: int) -> QColor | None:
    if not (0 <= n <= 255):
        return None
    if n < 16:
        return _PALETTE[n]
    if n < 232:
        n -= 16
        axes = (n // 36, (n // 6) % 6, n % 6)
        r, g, b = (0 if c == 0 else 55 + c * 40 for c in axes)
        return QColor(r, g, b)
    v = 8 + (n - 232) * 10
    return QColor(v, v, v)


def _consume_color(it: Iterator[int], selector: int, fmt: QTextCharFormat) -> None:
    try:
        mode = next(it)
        if mode == 5:
            color = _palette_256(next(it))
        elif mode == 2:
            r, g, b = next(it), next(it), next(it)
            color = QColor(r, g, b) if (0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255) else None
        else:
            return
    except StopIteration:
        return
    if color is None:
        return
    if selector == 38:
        fmt.setForeground(color)
    else:
        fmt.setBackground(color)


def _parse_sgr_params(params_str: str) -> list[int]:
    if not params_str:
        return [0]
    params: list[int] = []
    for part in params_str.split(";"):
        if not part:
            continue
        # Clamp oversized numeric tokens so untrusted SGR sequences cannot raise OverflowError.
        params.append(int(part) if len(part) <= 3 else 999)
    return params or [0]


def _apply_sgr(params_str: str, fmt: QTextCharFormat) -> QTextCharFormat:
    fmt = QTextCharFormat(fmt)
    it: Iterator[int] = iter(_parse_sgr_params(params_str))

    for p in it:
        match p:
            case 0:
                fmt = _base_fmt()
            case 1:
                fmt.setFontWeight(700)
            case 2:
                fmt.setFontWeight(300)
            case 3:
                fmt.setFontItalic(True)
            case 4:
                fmt.setFontUnderline(True)
            case 9:
                fmt.setFontStrikeOut(True)
            case 22:
                fmt.setFontWeight(400)
            case 23:
                fmt.setFontItalic(False)
            case 24:
                fmt.setFontUnderline(False)
            case 29:
                fmt.setFontStrikeOut(False)
            case 39:
                fmt.setForeground(DEFAULT_FG)
            case 49:
                fmt.clearBackground()
            case 38 | 48:
                _consume_color(it, p, fmt)
            case _ if 30 <= p <= 37:
                fmt.setForeground(_PALETTE[p - 30])
            case _ if 90 <= p <= 97:
                fmt.setForeground(_PALETTE[p - 90 + 8])
            case _ if 40 <= p <= 47:
                fmt.setBackground(_PALETTE[p - 40])
            case _ if 100 <= p <= 107:
                fmt.setBackground(_PALETTE[p - 100 + 8])

    return fmt


def iter_segments(text: str) -> Iterable[tuple[str, QTextCharFormat]]:
    """Yield `(plain_text, format)` pairs for each visually distinct run in `text`."""
    fmt = _base_fmt()
    for token in _SGR_RE.split(text):
        if not token:
            continue
        if token[0] == "\x1b":
            fmt = _apply_sgr(token[2:-1], fmt)
        else:
            yield token, fmt
