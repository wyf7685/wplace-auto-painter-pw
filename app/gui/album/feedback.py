from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from PySide6.QtCore import QSignalBlocker, Qt, Slot
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    FluentIcon,
    PushButton,
    SimpleCardWidget,
    StrongBodyLabel,
    SwitchButton,
    TransparentPushButton,
)

from app.i18n import LocalizedText, tr
from app.wplace.album.feedback import FeedbackStats

from ..signals import TypedSignal
from ..theme import colors, set_label_color
from ..update.progress import format_bytes
from ..widgets import ConfirmDialog, show_info_dialog

type FeedbackAction = Literal["enable", "disable", "clear", "export"]


class FeedbackCard(SimpleCardWidget):
    """Consent is independent of the album draft. The recorder owns the displayed state."""

    requested = TypedSignal[FeedbackAction, Path | None]()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._stats = FeedbackStats()
        self._notice: LocalizedText | None = None
        self._failed = False
        self._busy = False
        self._running = False
        self._pending = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 10, 16, 12)
        layout.setSpacing(8)
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(12)
        self.title = StrongBodyLabel(self)
        header.addWidget(self.title, 1, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.toggle = SwitchButton(self)
        self.toggle.setOnText("")
        self.toggle.setOffText("")
        self.toggle.label.hide()
        self.toggle.hBox.setSpacing(0)
        self.toggle.checkedChanged.connect(self._toggle)
        header.addWidget(self.toggle, 0, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(header)

        self.description = CaptionLabel(self)
        self.summary = BodyLabel(self)
        self.status = CaptionLabel(self)
        self.warning = CaptionLabel(self)
        for label in (self.description, self.summary, self.status, self.warning):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setMinimumWidth(0)
            layout.addWidget(label)
        set_label_color(self.description, colors.TEXT_MUTED)
        set_label_color(self.status, colors.TEXT_MUTED)
        set_label_color(self.warning, colors.ERROR_ACCENT)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 2, 0, 0)
        actions.setSpacing(8)
        self.details_button = TransparentPushButton(FluentIcon.INFO, "", self)
        self.details_button.clicked.connect(self._show_details)
        actions.addWidget(self.details_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        actions.addStretch(1)
        self.clear_button = PushButton(FluentIcon.DELETE, "", self)
        self.clear_button.clicked.connect(self._clear)
        actions.addWidget(self.clear_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.export_button = PushButton(FluentIcon.SAVE_AS, "", self)
        self.export_button.clicked.connect(self._export)
        actions.addWidget(self.export_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(actions)

    def _show_details(self) -> None:
        show_info_dialog(self.window(), tr("album.feedback.details"), tr("album.feedback.fields"))

    def _toggle(self, enabled: bool) -> None:
        # Restore the committed value before entering a modal event loop.
        with QSignalBlocker(self.toggle):
            self.toggle.setChecked(self._stats.enabled)
        if enabled and not ConfirmDialog.ask(
            self.window(),
            tr("album.feedback.confirm"),
            tr("album.feedback.description") + "\n\n" + tr("album.feedback.consent"),
        ):
            return
        if self.toggle.isEnabled():
            self.requested.emit("enable" if enabled else "disable", None)

    def _clear(self) -> None:
        if (
            ConfirmDialog.ask(self.window(), tr("album.feedback.clear"), tr("album.feedback.clear_confirm"))
            and self.clear_button.isEnabled()
        ):
            self.requested.emit("clear", None)

    def _export(self) -> None:
        dialog = QFileDialog(self.window(), tr("album.feedback.export"))
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setNameFilter("ZIP (*.zip)")
        dialog.setDefaultSuffix("zip")
        now = datetime.now(UTC).astimezone()
        dialog.selectFile(f"album-feedback-{now:%Y%m%d-%H%M%S}.zip")
        if dialog.exec() and self.export_button.isEnabled():
            self.requested.emit("export", Path(dialog.selectedFiles()[0]))
        dialog.deleteLater()

    def set_interaction(self, *, busy: bool, running: bool) -> None:
        self._busy = busy
        self._running = running
        self._refresh_actions()

    def _refresh_actions(self) -> None:
        available = not self._pending and not self._busy
        self.toggle.setEnabled(available)
        self.clear_button.setEnabled(available and not self._running)
        self.export_button.setEnabled(available and self._stats.events > 0)

    def begin(self) -> None:
        self._pending = True
        self._refresh_actions()
        self._refresh_status()

    def finish(self, stats: FeedbackStats, notice: LocalizedText | None, failed: bool) -> None:
        self._notice = notice
        self._failed = failed
        self._pending = False
        self.set_stats(stats)

    @Slot(object)
    def set_stats(self, stats: FeedbackStats) -> None:
        self._stats = stats
        if self.toggle.isChecked() != stats.enabled:
            with QSignalBlocker(self.toggle):
                self.toggle.setChecked(stats.enabled)
        self._refresh_actions()
        self._refresh_status()

    def _refresh_status(self) -> None:
        stats = self._stats
        self.summary.setText(
            tr(
                "album.feedback.summary",
                accounts=stats.accounts,
                cycles=stats.cycles,
                events=stats.events,
                size=format_bytes(stats.size),
            )
        )
        warnings = []
        status = ""
        if self._pending:
            status = tr("album.feedback.pending")
        elif self._notice is not None:
            if self._failed:
                warnings.append(self._notice.resolve())
            else:
                status = self._notice.resolve()
        if stats.failed and tr("album.feedback.failed") not in warnings:
            warnings.append(tr("album.feedback.failed"))
        if stats.dropped:
            warnings.append(tr("album.feedback.dropped", count=stats.dropped))
        self.status.setText(status)
        self.status.setVisible(bool(status))
        self.warning.setText("\n".join(warnings))
        self.warning.setVisible(bool(warnings))

    def retranslate(self) -> None:
        self.title.setText(tr("album.feedback.title"))
        self.toggle.setAccessibleName(self.title.text())
        self.description.setText(tr("album.feedback.description"))
        self.details_button.setText(tr("album.feedback.details"))
        self.clear_button.setText(tr("album.feedback.clear"))
        self.export_button.setText(tr("album.feedback.export"))
        self._refresh_status()
