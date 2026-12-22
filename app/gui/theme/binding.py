from dataclasses import dataclass
from typing import Protocol
from weakref import ref

lazy from PySide6.QtCore import QObject, SignalInstance
lazy from PySide6.QtGui import QColor
lazy from qfluentwidgets import isDarkTheme, qconfig, themeColor

from . import colors


@dataclass(frozen=True, slots=True)
class ThemeContext:
    dark: bool

    @property
    def accent(self) -> str:
        return themeColor().name()

    def choose[T](self, light: T, dark: T) -> T:
        return dark if self.dark else light

    def color(self, pair: colors.ColorPair) -> str:
        return self.choose(pair.light, pair.dark)


_LIGHT = ThemeContext(dark=False)
_DARK = ThemeContext(dark=True)


class ThemeAware(Protocol):
    @property
    def destroyed(self) -> SignalInstance: ...

    def _apply_theme(self, theme: ThemeContext, /) -> None: ...


class TextColorTarget(Protocol):
    def setTextColor(self, light: QColor, dark: QColor, /) -> None: ...  # noqa: N802


def set_label_color(widget: TextColorTarget, pair: colors.ColorPair) -> None:
    widget.setTextColor(QColor(pair.light), QColor(pair.dark))


def current_theme() -> ThemeContext:
    return _DARK if isDarkTheme() else _LIGHT


def bind_theme(widget: ThemeAware) -> None:
    # The global signal must not keep the widget alive through a bound method.
    owner = ref(widget)

    def refresh() -> None:
        if (target := owner()) is not None:
            target._apply_theme(current_theme())  # noqa: SLF001

    # Fluent replaces widget stylesheets after themeChanged.
    connection = qconfig.themeChangedFinished.connect(refresh)
    widget.destroyed.connect(lambda: QObject.disconnect(connection))
    refresh()
