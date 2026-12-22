# Match upstream API names while keeping the static base platform-independent.
# ruff: noqa: N802, N803, N815

from typing import ClassVar

from PySide6.QtCore import Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    FluentIconBase,
    NavigationInterface,
    NavigationItemPosition,
    NavigationTreeWidget,
    PrimaryPushButton,
)
from qfluentwidgets.window.stacked_widget import StackedWidget

class Dialog(QDialog):
    yesSignal: ClassVar[Signal]
    cancelSignal: ClassVar[Signal]
    content: str
    titleLabel: QLabel
    contentLabel: BodyLabel
    windowTitleLabel: QLabel
    buttonGroup: QFrame
    yesButton: PrimaryPushButton
    cancelButton: QPushButton
    vBoxLayout: QVBoxLayout
    textLayout: QVBoxLayout
    buttonLayout: QHBoxLayout

    def __init__(self, title: str, content: str, parent: QWidget | None = None) -> None: ...
    def setTitleBarVisible(self, isVisible: bool) -> None: ...
    def setResizeEnabled(self, isEnabled: bool) -> None: ...
    def setContentCopyable(self, isCopyable: bool) -> None: ...
    def hideYesButton(self) -> None: ...
    def hideCancelButton(self) -> None: ...

class FluentWindow(QWidget):
    navigationInterface: NavigationInterface
    stackedWidget: StackedWidget

    def __init__(self, parent: QWidget | None = None) -> None: ...
    def addSubInterface(
        self,
        interface: QWidget,
        icon: FluentIconBase | QIcon | str,
        text: str,
        position: NavigationItemPosition = ...,
        parent: QWidget | str | None = None,
        isTransparent: bool = False,
    ) -> NavigationTreeWidget: ...
    def switchTo(self, interface: QWidget) -> None: ...
