from collections.abc import Callable, Sequence
from typing import Literal

from qfluentwidgets import MessageBoxBase
lazy from PySide6.QtCore import Qt
lazy from PySide6.QtWidgets import QHBoxLayout, QWidget
lazy from qfluentwidgets import FluentIcon, IconWidget, InfoBarIcon, PushButton, SubtitleLabel

lazy from app.i18n import tr

from ._frameless import Dialog

type UnsavedChoice = Literal["save", "discard", "cancel"]


def configure_dialog_footer(
    dialog: MessageBoxBase,
    *,
    left_widgets: Sequence[QWidget] = (),
    yes_min_width: int = 104,
    cancel_min_width: int = 96,
) -> None:
    """Apply a consistent right-aligned Fluent action footer to a MessageBoxBase dialog."""
    while dialog.buttonLayout.count():
        dialog.buttonLayout.takeAt(0)
    dialog.buttonLayout.setContentsMargins(24, 14, 24, 14)
    dialog.buttonLayout.setSpacing(10)
    for widget in left_widgets:
        dialog.buttonLayout.addWidget(widget, alignment=Qt.AlignmentFlag.AlignVCenter)
    dialog.buttonLayout.addStretch(1)
    dialog.cancelButton.setMinimumWidth(cancel_min_width)
    dialog.yesButton.setMinimumWidth(yes_min_width)
    dialog.buttonLayout.addWidget(dialog.cancelButton, alignment=Qt.AlignmentFlag.AlignVCenter)
    dialog.buttonLayout.addWidget(dialog.yesButton, alignment=Qt.AlignmentFlag.AlignVCenter)


def _polish_dialog_shell(dialog: Dialog, title: str, content: str, icon: InfoBarIcon) -> None:
    dialog.setTitleBarVisible(False)
    dialog.setWindowTitle(title)

    while dialog.textLayout.count():
        dialog.textLayout.takeAt(0)
    dialog.titleLabel.hide()

    dialog.textLayout.setContentsMargins(24, 22, 24, 18)
    dialog.textLayout.setSpacing(12)

    header = QHBoxLayout()
    header.setContentsMargins(0, 0, 0, 0)
    header.setSpacing(10)
    icon_widget = IconWidget(icon, dialog)
    icon_widget.setFixedSize(20, 20)
    subtitle = SubtitleLabel(title, dialog)
    header.addWidget(icon_widget, alignment=Qt.AlignmentFlag.AlignVCenter)
    header.addWidget(subtitle, stretch=1, alignment=Qt.AlignmentFlag.AlignVCenter)

    dialog.contentLabel.setText(content)
    dialog.contentLabel.setWordWrap(True)
    dialog.contentLabel.setMinimumWidth(360)
    dialog.contentLabel.setMaximumWidth(460)

    dialog.textLayout.addLayout(header)
    dialog.textLayout.addWidget(dialog.contentLabel)
    dialog.buttonGroup.setFixedHeight(66)


def _finalize_dialog_size(dialog: Dialog, *, min_width: int = 420, max_width: int = 540) -> None:
    dialog.setMinimumSize(min_width, 0)
    dialog.setMaximumSize(max_width, 16_777_215)
    dialog.adjustSize()
    width = max(min_width, min(max_width, dialog.sizeHint().width()))
    height = max(168, dialog.sizeHint().height())
    dialog.setFixedSize(width, height)


class ConfirmDialog(Dialog):
    """Theme-aware top-level Fluent confirmation modal replacing native QMessageBox.question."""

    def __init__(
        self,
        title: str,
        content: str,
        parent: QWidget | None = None,
        *,
        yes_text: str | None = None,
        no_text: str | None = None,
        default_yes: bool = False,
        icon: InfoBarIcon | None = None,
    ) -> None:
        super().__init__(title, content, parent)
        _polish_dialog_shell(self, title, content, InfoBarIcon.WARNING if icon is None else icon)

        while self.buttonLayout.count():
            self.buttonLayout.takeAt(0)
        self.buttonLayout.setContentsMargins(24, 14, 24, 14)
        self.buttonLayout.setSpacing(10)

        self.yesButton.setText(tr("common.ok") if yes_text is None else yes_text)
        self.yesButton.setMinimumWidth(96)
        self.cancelButton.setDefault(False)
        self.cancelButton.setAutoDefault(False)
        self.cancelButton.hide()

        self.no_button = PushButton(tr("common.cancel") if no_text is None else no_text, self.buttonGroup)
        self.no_button.setMinimumWidth(96)
        self.no_button.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect)
        self.no_button.clicked.connect(self.reject)
        self.yes_button = self.yesButton

        self.buttonLayout.addStretch(1)
        self.buttonLayout.addWidget(self.no_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.buttonLayout.addWidget(self.yes_button, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.yes_button.setAutoDefault(True)
        self.no_button.setAutoDefault(True)
        self.yes_button.setDefault(default_yes)
        self.no_button.setDefault(not default_yes)
        (self.yes_button if default_yes else self.no_button).setFocus()

        _finalize_dialog_size(self)

    @classmethod
    def ask(
        cls,
        parent: QWidget | None,
        title: str,
        content: str,
        *,
        yes_text: str | None = None,
        no_text: str | None = None,
        default_yes: bool = False,
    ) -> bool:
        dialog = cls(title, content, parent, yes_text=yes_text, no_text=no_text, default_yes=default_yes)
        accepted = dialog.exec() == int(dialog.DialogCode.Accepted)
        dialog.deleteLater()
        return accepted


class UnsavedChangesDialog(Dialog):
    """Non-blocking Fluent 3-action prompt for saving, discarding, or cancelling."""

    def __init__(
        self,
        parent: QWidget | None,
        *,
        on_result: Callable[[UnsavedChoice], None],
    ) -> None:
        title = tr("dialog.unsaved.title")
        content = tr("dialog.unsaved.content")
        super().__init__(title, content, parent)
        self._choice: UnsavedChoice = "cancel"
        self._on_result = on_result
        _polish_dialog_shell(self, title, content, InfoBarIcon.WARNING)

        while self.buttonLayout.count():
            self.buttonLayout.takeAt(0)
        self.buttonLayout.setContentsMargins(24, 14, 24, 14)
        self.buttonLayout.setSpacing(10)

        self.cancelButton.setDefault(False)
        self.cancelButton.setAutoDefault(False)
        self.cancelButton.hide()
        self.save_button = self.yesButton
        self.save_button.setIcon(FluentIcon.SAVE)
        self.save_button.setText(tr("dialog.unsaved.save"))
        self.save_button.setMinimumWidth(104)

        self.discard_button = PushButton(tr("dialog.unsaved.discard"), self.buttonGroup)
        self.discard_button.setMinimumWidth(96)
        self.discard_button.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect)

        self.cancel_button = PushButton(tr("common.cancel"), self.buttonGroup)
        self.cancel_button.setMinimumWidth(92)
        self.cancel_button.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect)

        self.save_button.clicked.disconnect()
        self.save_button.clicked.connect(self._choose_save)
        self.discard_button.clicked.connect(self._choose_discard)
        self.cancel_button.clicked.connect(self._choose_cancel)

        self.buttonLayout.addWidget(self.discard_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.buttonLayout.addStretch(1)
        self.buttonLayout.addWidget(self.cancel_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.buttonLayout.addWidget(self.save_button, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.save_button.setAutoDefault(True)
        self.discard_button.setAutoDefault(True)
        self.cancel_button.setAutoDefault(True)
        self.save_button.setDefault(True)
        self.discard_button.setDefault(False)
        self.cancel_button.setDefault(False)
        self.save_button.setFocus()

        _finalize_dialog_size(self, min_width=460, max_width=560)
        self.finished.connect(self._emit_result)

    def _choose_save(self) -> None:
        self._choice = "save"
        self.accept()

    def _choose_discard(self) -> None:
        self._choice = "discard"
        self.accept()

    def _choose_cancel(self) -> None:
        self._choice = "cancel"
        self.reject()

    def _emit_result(self, _code: int) -> None:
        choice = self._choice
        self.deleteLater()
        self._on_result(choice)


def show_info_dialog(parent: QWidget | None, title: str, content: str) -> None:
    dialog = Dialog(title, content, parent)
    _polish_dialog_shell(dialog, title, content, InfoBarIcon.INFORMATION)
    while dialog.buttonLayout.count():
        dialog.buttonLayout.takeAt(0)
    dialog.buttonLayout.setContentsMargins(24, 14, 24, 14)
    dialog.cancelButton.setDefault(False)
    dialog.cancelButton.setAutoDefault(False)
    dialog.cancelButton.hide()
    dialog.yesButton.setText(tr("common.ok"))
    dialog.yesButton.setMinimumWidth(96)
    dialog.yesButton.setAutoDefault(True)
    dialog.yesButton.setDefault(True)
    dialog.yesButton.setFocus()
    dialog.buttonLayout.addStretch(1)
    dialog.buttonLayout.addWidget(dialog.yesButton, alignment=Qt.AlignmentFlag.AlignVCenter)
    _finalize_dialog_size(dialog)
    dialog.exec()
    dialog.deleteLater()
