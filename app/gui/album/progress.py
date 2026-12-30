"""Account progress presentation and snapshot scheduling helpers for the album page."""

import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from time import time_ns
from typing import Literal, LiteralString, override

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CheckBox,
    FluentIcon,
    IconWidget,
    InfoBarIcon,
    PushButton,
    SimpleCardWidget,
    StrongBodyLabel,
)

from app.i18n import tr
from app.wplace.album.progress import RARITY_TOTALS, AlbumProgress, AlbumStatus, RunPhase, UserRunSnapshot
from app.wplace.album.task import AlbumWindow

from ..config.forms.feedback import ErrorLabel
from ..signals import TypedSignal
from ..theme import ThemeContext, bind_theme, colors, set_label_color
from ..widgets import NoticeBanner, StatusPill
from .accounts import AlbumIssue, ParticipationState

__all__ = [
    "STICKER_TOTAL",
    "AccountDetails",
    "AccountRow",
    "AlbumSchedule",
    "PaintSchedule",
    "ProgressView",
    "album_schedule",
    "format_duration",
    "paint_schedule",
    "render_album_schedule",
    "render_paint_schedule",
    "render_task",
]

STICKER_TOTAL = 50
_REWARD_LIMIT = 25
_CHECKBOX_COLUMN_WIDTH = 29
_COLUMN_STRETCH = (0, 6, 5, 3, 2, 2, 3, 5)
_UPGRADE_KEYS: dict[str, LiteralString] = {
    "tools": "album.page.upgrade.tools",
    "luck": "album.page.upgrade.luck",
    "cell": "album.page.upgrade.cell",
    "recharge": "album.page.upgrade.recharge",
    "coins": "album.page.upgrade.coins",
    "bonus": "album.page.upgrade.bonus",
    "festive": "album.page.upgrade.festive",
}

type AlbumScheduleKind = Literal[
    "pending",
    "running",
    "normal",
    "merged",
    "early",
    "waiting_paint",
    "finished",
    "not_joined",
    "error",
    "inactive",
    "stopped",
]
type PaintScheduleKind = Literal["none", "at", "now", "retry", "waiting_album", "finished", "error", "stopped"]


@dataclass(frozen=True, slots=True)
class AlbumSchedule:
    kind: AlbumScheduleKind
    at: float | None = None


@dataclass(frozen=True, slots=True)
class PaintSchedule:
    kind: PaintScheduleKind
    at: float | None = None


_PHASE_TONES: dict[RunPhase, colors.SemanticTone] = {
    RunPhase.STARTING: "info",
    RunPhase.PAINTING: "success",
    RunPhase.ALBUM: "info",
    RunPhase.WAITING: "neutral",
    RunPhase.FINISHED: "success",
    RunPhase.ERROR: "error",
    RunPhase.STOPPED: "neutral",
}
_ALBUM_STATUS_TONES: dict[AlbumStatus, colors.SemanticTone] = {
    AlbumStatus.PENDING: "neutral",
    AlbumStatus.ACTIVE: "info",
    AlbumStatus.FINISHED: "success",
    AlbumStatus.NOT_JOINED: "warning",
    AlbumStatus.ERROR: "error",
    AlbumStatus.INACTIVE: "neutral",
}


def format_duration(seconds: float) -> str:
    total = math.ceil(max(0.0, seconds))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    if days:
        clock = f"{hours:02d}:{minutes:02d}:{secs:02d}"
        return tr("album.page.duration.days", days=days, time=clock)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_observed(observed_at: datetime) -> str:
    return observed_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _estimate_energy(album: AlbumProgress, now_ms: int) -> tuple[int, float]:
    """Project from observed energy, carrying only the unfinished recharge interval."""
    interval = round(album.recharge_seconds * 1000)
    observed = round(album.observed_at.timestamp() * 1000)
    partial = max(0, observed - album.charge_at) % interval if album.charge_at else 0
    elapsed = max(0, now_ms - observed) + partial
    energy = min(album.capacity, album.energy + elapsed // interval)
    remaining = max(0, (album.capacity - album.energy) * interval - elapsed)
    return energy, remaining / 1000


def album_schedule(snapshot: UserRunSnapshot, now: float) -> AlbumSchedule:
    status = snapshot.album_status
    phase = snapshot.phase
    if status is AlbumStatus.NOT_JOINED:
        return AlbumSchedule("not_joined")
    if status is AlbumStatus.INACTIVE:
        return AlbumSchedule("inactive")
    if status is AlbumStatus.ERROR or phase is RunPhase.ERROR:
        return AlbumSchedule("error")
    if status is AlbumStatus.FINISHED or phase is RunPhase.FINISHED:
        return AlbumSchedule("finished")
    if phase is RunPhase.STOPPED:
        return AlbumSchedule("stopped")
    if phase is RunPhase.ALBUM:
        return AlbumSchedule("running")
    window: AlbumWindow | None = snapshot.album_window
    if window is None:
        return AlbumSchedule("pending")
    if phase is RunPhase.PAINTING and window.preferred_at <= now:
        return AlbumSchedule("waiting_paint")
    paint_at = snapshot.paint_at
    if paint_at is not None:
        if window.eligible_at <= paint_at < window.preferred_at:
            return AlbumSchedule("early", paint_at)
        if window.preferred_at <= paint_at <= window.latest_at:
            return AlbumSchedule("merged", paint_at)
    target = window.wake_at(paint_at) if paint_at is not None else window.preferred_at
    return AlbumSchedule("normal", target)


def paint_schedule(snapshot: UserRunSnapshot, now: float) -> PaintSchedule:
    phase = snapshot.phase
    paint_at = snapshot.paint_at
    if snapshot.paint_retry and paint_at is not None:
        return PaintSchedule("retry", paint_at)
    if phase is RunPhase.PAINTING:
        return PaintSchedule("now")
    if phase is RunPhase.ALBUM:
        if paint_at is None:
            return PaintSchedule("none")
        if paint_at <= now:
            return PaintSchedule("waiting_album")
        return PaintSchedule("at", paint_at)
    if phase is RunPhase.FINISHED:
        return PaintSchedule("finished")
    if phase is RunPhase.ERROR:
        return PaintSchedule("error")
    if phase is RunPhase.STOPPED:
        return PaintSchedule("stopped")
    if paint_at is None:
        return PaintSchedule("none")
    if paint_at <= now:
        return PaintSchedule("now")
    return PaintSchedule("at", paint_at)


def render_task(snapshot: UserRunSnapshot | None, *, stale: bool) -> str:
    if snapshot is None:
        return tr("album.page.task.pending")
    phase_text = tr(snapshot.phase.tr_key())
    if stale:
        return tr("album.page.task.stale", phase=phase_text)
    return phase_text


def render_paint_schedule(schedule: PaintSchedule, now: float) -> str:
    if schedule.kind == "at" and schedule.at is not None:
        return format_duration(schedule.at - now)
    if schedule.kind == "retry":
        remaining = 0.0 if schedule.at is None else schedule.at - now
        return tr("album.page.paint.retry", time=format_duration(remaining))
    if schedule.kind == "now":
        return tr("album.page.time.now")
    if schedule.kind == "waiting_album":
        return tr("album.page.paint.after_album")
    return tr("album.page.value.none")


def render_album_schedule(schedule: AlbumSchedule, now: float) -> str:
    if schedule.kind in {"normal", "merged", "early"} and schedule.at is not None:
        remaining = format_duration(schedule.at - now)
        if schedule.kind == "normal":
            return remaining
        if schedule.kind == "merged":
            return tr("album.page.album.with_paint", time=remaining)
        return tr("album.page.album.early", time=remaining)
    match schedule.kind:
        case "pending":
            return tr("album.page.album.pending")
        case "running":
            return tr("album.page.album.running")
        case "waiting_paint":
            return tr("album.page.album.waiting_paint")
        case "finished":
            return tr("album.page.album.finished")
        case "not_joined":
            return tr("album.page.album.not_joined")
        case "error":
            return tr("album.page.album.error")
        case "inactive":
            return tr("album.page.album.inactive")
        case "stopped":
            return tr("album.page.album.stopped")
        case _:
            return tr("album.page.value.none")


def format_upgrades(upgrades: tuple[str, ...]) -> str:
    if not upgrades:
        return tr("album.page.details.upgrades_empty")
    counts: dict[str, int] = {}
    for name in upgrades:
        counts[name] = counts.get(name, 0) + 1
    parts: list[str] = []
    for name, count in counts.items():
        key = _UPGRADE_KEYS.get(name)
        label = tr(key) if key is not None else name
        parts.append(tr("album.page.details.upgrade_item", name=label, count=count) if count > 1 else label)
    return ", ".join(parts)


class _ElidedBodyLabel(BodyLabel):
    """Single-line BodyLabel that elides overflowing text while preserving text()."""

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        rect = self.contentsRect()
        elided = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, rect.width())
        self.style().drawItemText(
            painter,
            rect,
            int(self.alignment() | Qt.AlignmentFlag.AlignVCenter),
            self.palette(),
            self.isEnabled(),
            elided,
            self.foregroundRole(),
        )


class AccountRow(QFrame):
    clicked = TypedSignal[str]()
    check_toggled = TypedSignal[str, bool]()

    def __init__(self, key: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.key = key
        self._selected = False
        self._updating = False
        self._theme: ThemeContext | None = None
        self.setObjectName("albumAccountRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        layout = QGridLayout(self)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setHorizontalSpacing(10)
        layout.setVerticalSpacing(0)
        self.checkbox = CheckBox(self)
        self.checkbox.setFixedWidth(_CHECKBOX_COLUMN_WIDTH)
        self.checkbox.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout.setColumnMinimumWidth(0, _CHECKBOX_COLUMN_WIDTH)
        layout.addWidget(self.checkbox, 0, 0, alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.account_label = self._data_label()
        self.task_label = self._data_label()
        self.energy_label = self._data_label()
        self.gold_label = self._data_label()
        self.stickers_label = self._data_label()
        self.paint_label = self._data_label()
        self.album_label = self._data_label()
        for index, (label, stretch) in enumerate(
            zip(
                (
                    self.account_label,
                    self.task_label,
                    self.energy_label,
                    self.gold_label,
                    self.stickers_label,
                    self.paint_label,
                    self.album_label,
                ),
                _COLUMN_STRETCH[1:],
                strict=True,
            ),
            start=1,
        ):
            layout.addWidget(label, 0, index, alignment=Qt.AlignmentFlag.AlignVCenter)
            layout.setColumnStretch(index, stretch)
        layout.setColumnStretch(0, _COLUMN_STRETCH[0])
        self.reward_limit_label = CaptionLabel(self)
        self.reward_limit_label.setTextFormat(Qt.TextFormat.PlainText)
        self.reward_limit_label.setMinimumWidth(0)
        self.reward_limit_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.reward_limit_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.reward_limit_label.hide()
        layout.addWidget(self.reward_limit_label, 1, 1, 1, 2)
        self.history_label = CaptionLabel(self)
        set_label_color(self.history_label, colors.TEXT_MUTED)
        layout.addWidget(self.history_label, 1, 3, 1, 3)

        self.checkbox.toggled.connect(self._on_toggled)
        self.checkbox.clicked.connect(lambda: self.clicked.emit(self.key))
        bind_theme(self)

    def _data_label(self) -> BodyLabel:
        label = _ElidedBodyLabel(self)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setMinimumWidth(0)
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        return label

    def _on_toggled(self, checked: bool) -> None:
        if not self._updating:
            self.check_toggled.emit(self.key, bool(checked))

    def set_content(
        self,
        *,
        identifier: str,
        task: str,
        historical: bool,
        reward_limit_copies: int | None = None,
        energy: str,
        gold: str,
        stickers: str,
        next_paint: str,
        next_album: str,
        checked: bool,
        check_enabled: bool,
        check_tooltip: str,
        selected: bool,
    ) -> None:
        self._updating = True
        try:
            self.checkbox.setChecked(checked)
            self.checkbox.setEnabled(check_enabled)
        finally:
            self._updating = False
        self.checkbox.setToolTip(check_tooltip)
        if reward_limit_copies is not None:
            text = tr("album.page.accounts.reward_limit", copies=reward_limit_copies)
            self.reward_limit_label.setText(text)
            self.reward_limit_label.setToolTip(text)
            set_label_color(self.reward_limit_label, colors.PILLS["warning"].fg if checked else colors.TEXT_MUTED)
            self.reward_limit_label.show()
        else:
            self.reward_limit_label.clear()
            self.reward_limit_label.hide()
        self.history_label.setVisible(historical)
        if historical:
            self.history_label.setText(tr("album.page.details.history"))
        for label, text in (
            (self.account_label, identifier),
            (self.task_label, task),
            (self.energy_label, energy),
            (self.gold_label, gold),
            (self.stickers_label, stickers),
            (self.paint_label, next_paint),
            (self.album_label, next_album),
        ):
            label.setText(text)
            label.setToolTip(text)
        self.account_label.setAccessibleName(identifier)
        self._selected = selected
        self._refresh_style()

    def update_times(self, next_paint: str, next_album: str) -> None:
        for label, text in ((self.paint_label, next_paint), (self.album_label, next_album)):
            if label.text() != text:
                label.setText(text)
                label.setToolTip(text)

    def _apply_theme(self, theme: ThemeContext) -> None:
        self._theme = theme
        self._refresh_style()

    def _refresh_style(self) -> None:
        theme = self._theme
        if theme is None:
            return
        if self._selected:
            background = theme.choose("rgba(14, 165, 233, 0.09)", "rgba(56, 189, 248, 0.12)")
            border = theme.choose("rgba(2, 132, 199, 0.34)", "rgba(56, 189, 248, 0.38)")
            self.setStyleSheet(
                f"QFrame#albumAccountRow {{ background-color: {background}; border: 1px solid {border}; "
                "border-radius: 6px; }"
            )
        else:
            hover_bg = theme.color(colors.SURFACE_SUBTLE)
            hover_border = theme.color(colors.BORDER_SUBTLE)
            self.setStyleSheet(
                "QFrame#albumAccountRow { background-color: transparent; border: 1px solid transparent; "
                "border-radius: 6px; }"
                f"QFrame#albumAccountRow:hover {{ background-color: {hover_bg}; border-color: {hover_border}; }}"
            )

    @override
    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.key)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit(self.key)
            event.accept()
            return
        super().keyPressEvent(event)


class _RewardNotice(QFrame):
    """Subtle neutral callout for static album reward rules."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("albumRewardNotice")
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 12, 8)
        row.setSpacing(8)
        icon = IconWidget(InfoBarIcon.INFORMATION, self)
        icon.setFixedSize(14, 14)
        self.label = CaptionLabel(self)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        set_label_color(self.label, colors.TEXT_MUTED)
        row.addWidget(icon, alignment=Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.label, 1)
        bind_theme(self)

    def _apply_theme(self, theme: ThemeContext) -> None:
        bg = theme.color(colors.SURFACE_SUBTLE)
        border = theme.color(colors.BORDER_SUBTLE)
        self.setStyleSheet(
            f"QFrame#albumRewardNotice {{ background-color: {bg}; border: 1px solid {border}; border-radius: 6px; }}"
        )


class UnresolvedRow(NoticeBanner):
    remove_requested = TypedSignal[str]()

    def __init__(self, identifier: str, parent: QWidget | None = None) -> None:
        super().__init__("warning", parent)
        self.identifier = identifier
        self.button = PushButton(FluentIcon.CLOSE, "", self)
        self.row.addWidget(self.button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.button.clicked.connect(lambda: self.remove_requested.emit(self.identifier))
        self.retranslate()

    def retranslate(self) -> None:
        self.label.setText(tr("album.page.accounts.missing", identifier=self.identifier))
        self.button.setText(tr("album.page.accounts.remove_missing"))


class AccountDetails(QWidget):
    """Selected account detail card body: resources, rarity, upgrades, totals and schedule."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._values: dict[str, BodyLabel] = {}
        self._static_labels: list[tuple[QLabel, LiteralString]] = []
        self._section_dividers: list[QFrame] = []
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        self.placeholder = BodyLabel(self)
        self.placeholder.setObjectName("albumDetailsPlaceholder")
        self.placeholder.setWordWrap(True)
        self.placeholder.setTextFormat(Qt.TextFormat.PlainText)
        set_label_color(self.placeholder, colors.TEXT_MUTED)
        root.addWidget(self.placeholder)

        self.body = QWidget(self)
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(8)
        root.addWidget(self.body)

        identity = QWidget(self.body)
        identity_layout = QHBoxLayout(identity)
        identity_layout.setContentsMargins(0, 0, 0, 0)
        identity_layout.setSpacing(8)
        self.name_label = StrongBodyLabel(identity)
        self.name_label.setTextFormat(Qt.TextFormat.PlainText)
        self.name_label.setWordWrap(True)
        identity_layout.addWidget(self.name_label, 1, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.phase_pill = StatusPill(identity, show_dot=True)
        self.album_pill = StatusPill(identity)
        self.stale_pill = StatusPill(identity, show_dot=True)
        for pill in (self.phase_pill, self.album_pill, self.stale_pill):
            identity_layout.addWidget(pill, 0, alignment=Qt.AlignmentFlag.AlignVCenter)
        body_layout.addWidget(identity)

        self.reward_limit_banner = NoticeBanner("warning", self.body)
        self.reward_limit_banner.hide()
        body_layout.addWidget(self.reward_limit_banner)

        self.note_label = CaptionLabel(self.body)
        self.note_label.setWordWrap(True)
        self.note_label.setTextFormat(Qt.TextFormat.PlainText)
        set_label_color(self.note_label, colors.TEXT_MUTED)
        body_layout.addWidget(self.note_label)
        self.updated_label = CaptionLabel(self.body)
        self.updated_label.setWordWrap(True)
        self.updated_label.setTextFormat(Qt.TextFormat.PlainText)
        set_label_color(self.updated_label, colors.TEXT_MUTED)
        body_layout.addWidget(self.updated_label)

        self._add_section(body_layout, "album.page.details.section.resources", first=True)
        self._add_stat_grid(
            body_layout,
            columns=4,
            stats=(
                ("energy", "album.page.stat.energy"),
                ("gold", "album.page.stat.gold"),
                ("packs", "album.page.stat.packs"),
                ("bar", "album.page.stat.bar"),
                ("stickers", "album.page.stat.stickers"),
                ("copies", "album.page.stat.copies"),
                ("mice", "album.page.stat.mice"),
                ("clicks", "album.page.stat.clicks"),
            ),
        )
        self._add_stat_grid(
            body_layout,
            columns=2,
            stats=(
                ("estimated_energy", "album.page.stat.estimated_energy"),
                ("time_to_full", "album.page.stat.time_to_full"),
            ),
        )
        self._add_section(body_layout, "album.page.details.section.rarity")
        self._add_stat_grid(
            body_layout,
            columns=4,
            stats=(
                ("rarity.common", "album.page.rarity.common"),
                ("rarity.rare", "album.page.rarity.rare"),
                ("rarity.epic", "album.page.rarity.epic"),
                ("rarity.legendary", "album.page.rarity.legendary"),
            ),
        )
        self._add_section(body_layout, "album.page.details.section.upgrades")
        self.upgrades_value = BodyLabel(self.body)
        self.upgrades_value.setObjectName("albumStat.upgrades")
        self.upgrades_value.setTextFormat(Qt.TextFormat.PlainText)
        self.upgrades_value.setWordWrap(True)
        self.upgrades_value.setMinimumWidth(0)
        self.upgrades_value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        body_layout.addWidget(self.upgrades_value)
        self._add_section(body_layout, "album.page.details.section.last_run")
        self._add_stat_grid(
            body_layout,
            columns=3,
            stats=(
                ("last.holds", "album.page.last.holds"),
                ("last.taps", "album.page.last.taps"),
                ("last.opened", "album.page.last.opened"),
                ("last.pasted", "album.page.last.pasted"),
                ("last.trades", "album.page.last.trades"),
                ("last.spent", "album.page.last.spent"),
            ),
        )
        self._add_section(body_layout, "album.page.details.section.schedule")
        self._add_stat_grid(
            body_layout,
            columns=2,
            stats=(
                ("next_paint", "album.page.details.next_paint"),
                ("next_album", "album.page.details.next_album"),
            ),
        )

        self.show_message("")
        bind_theme(self)

    def _add_section(self, layout: QVBoxLayout, key: LiteralString, *, first: bool = False) -> None:
        if not first:
            layout.addSpacing(2)
            divider = QFrame(self.body)
            divider.setObjectName("albumDetailsSectionDivider")
            divider.setFixedHeight(1)
            self._section_dividers.append(divider)
            layout.addWidget(divider)
        label = StrongBodyLabel(self.body)
        label.setText(tr(key))
        self._static_labels.append((label, key))
        layout.addWidget(label)

    def _apply_theme(self, theme: ThemeContext) -> None:
        line = theme.color(colors.DIVIDER_SUBTLE)
        style = f"QFrame#albumDetailsSectionDivider {{ background-color: {line}; border: none; }}"
        for divider in self._section_dividers:
            divider.setStyleSheet(style)

    def _add_stat_grid(
        self,
        layout: QVBoxLayout,
        *,
        columns: int,
        stats: tuple[tuple[str, LiteralString], ...],
    ) -> None:
        host = QWidget(self.body)
        grid = QGridLayout(host)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        for index, (name, key) in enumerate(stats):
            cell = QWidget(host)
            cell_layout = QVBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            cell_layout.setSpacing(1)
            caption = CaptionLabel(cell)
            caption.setText(tr(key))
            caption.setTextFormat(Qt.TextFormat.PlainText)
            caption.setWordWrap(True)
            caption.setMinimumWidth(0)
            caption.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            set_label_color(caption, colors.TEXT_MUTED)
            self._static_labels.append((caption, key))
            value = BodyLabel(cell)
            value.setObjectName(f"albumStat.{name}")
            value.setTextFormat(Qt.TextFormat.PlainText)
            value.setWordWrap(True)
            value.setMinimumWidth(0)
            value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            self._values[name] = value
            cell_layout.addWidget(caption)
            cell_layout.addWidget(value)
            row, column = divmod(index, columns)
            grid.addWidget(cell, row, column)
            grid.setColumnStretch(column, 1)
        layout.addWidget(host)

    def show_message(self, message: str) -> None:
        self.placeholder.setText(message)
        self.placeholder.setVisible(bool(message))
        self.body.setVisible(not message)

    def render_snapshot(
        self,
        identifier: str,
        snapshot: UserRunSnapshot | None,
        album: AlbumProgress | None,
        now: float,
        *,
        historical: bool,
        runtime_active: bool,
        participation_mode: Literal["all", "specified"] = "all",
        participating: bool = True,
    ) -> None:
        self.show_message("")
        display_name = identifier or tr("album.page.account.unnamed")
        self.name_label.setText(display_name)
        self.name_label.setToolTip(display_name)
        self.phase_pill.setVisible(
            snapshot is not None
            and (
                runtime_active
                or not historical
                or snapshot.phase in (RunPhase.FINISHED, RunPhase.ERROR, RunPhase.STOPPED)
            )
        )
        self.album_pill.setVisible(
            snapshot is not None
            and (runtime_active or not historical or snapshot.album_status in (AlbumStatus.FINISHED, AlbumStatus.ERROR))
        )
        if snapshot is not None:
            self.phase_pill.label.setText(tr(snapshot.phase.tr_key()))
            self.phase_pill.set_tone(_PHASE_TONES[snapshot.phase])
            self.album_pill.label.setText(tr(snapshot.album_status.tr_key()))
            self.album_pill.set_tone(_ALBUM_STATUS_TONES[snapshot.album_status])
        stale = not runtime_active and not historical
        self.stale_pill.setVisible(stale or historical)
        if historical:
            self.stale_pill.label.setText(tr("album.page.details.history"))
            self.stale_pill.set_tone("neutral")
        elif stale:
            self.stale_pill.label.setText(tr("album.page.details.stale"))
            self.stale_pill.set_tone("warning")
        none_text = tr("album.page.value.none")
        if album is None:
            for value in self._values.values():
                value.setText(none_text)
            self.upgrades_value.setText(none_text)
            self.updated_label.clear()
            self.updated_label.hide()
            self.reward_limit_banner.hide()
            notes = [tr("album.page.details.no_album")]
        else:
            self._fill_album(album)
            self.update_estimate(album)
            self.updated_label.setText(tr("album.page.details.updated", time=format_observed(album.observed_at)))
            self.updated_label.show()
            notes = []
            if album.copies >= _REWARD_LIMIT:
                if participating:
                    limit_key: LiteralString = (
                        "album.page.details.reward_limit"
                        if participation_mode == "all"
                        else "album.page.details.reward_limit_specified"
                    )
                    self.reward_limit_banner.label.setText(tr(limit_key, copies=album.copies))
                    self.reward_limit_banner.show()
                else:
                    self.reward_limit_banner.hide()
                    notes.append(tr("album.page.details.reward_limit_excluded", copies=album.copies))
            else:
                self.reward_limit_banner.hide()
        if historical:
            notes.append(tr("album.page.details.history_hint"))
        elif stale:
            notes.append(tr("album.page.details.stale_hint"))
        if notes:
            self.note_label.setText("\n".join(notes))
            self.note_label.show()
        else:
            self.note_label.clear()
            self.note_label.hide()
        if snapshot is not None and runtime_active:
            self.update_times(snapshot, now)
        else:
            self._values["next_paint"].setText(none_text)
            self._values["next_album"].setText(none_text)

    def update_estimate(self, album: AlbumProgress) -> None:
        energy, remaining = _estimate_energy(album, time_ns() // 1_000_000)
        self._values["estimated_energy"].setText(f"{energy} / {album.capacity}")
        self._values["time_to_full"].setText(format_duration(remaining))

    def _fill_album(self, album: AlbumProgress) -> None:
        values = self._values
        values["energy"].setText(f"{album.energy} / {album.capacity}")
        values["gold"].setText(str(album.gold))
        values["packs"].setText(str(album.packs))
        values["bar"].setText(str(album.bar))
        values["stickers"].setText(f"{album.placed} / {STICKER_TOTAL}")
        values["copies"].setText(str(album.copies))
        values["mice"].setText(str(album.mice))
        values["clicks"].setText(str(album.clicks))
        rarity_keys = ("rarity.common", "rarity.rare", "rarity.epic", "rarity.legendary")
        for index, key in enumerate(rarity_keys):
            if index < len(album.rarity):
                values[key].setText(f"{album.rarity[index]} / {RARITY_TOTALS[index]}")
            else:
                values[key].setText(tr("album.page.value.none"))
        self.upgrades_value.setText(format_upgrades(album.upgrades))
        values["last.holds"].setText(str(album.holds))
        values["last.taps"].setText(str(album.taps))
        values["last.opened"].setText(str(album.opened))
        values["last.pasted"].setText(str(album.pasted))
        values["last.trades"].setText(str(album.trades))
        values["last.spent"].setText(str(album.spent))

    def update_times(self, snapshot: UserRunSnapshot, now: float) -> None:
        self._values["next_paint"].setText(render_paint_schedule(paint_schedule(snapshot, now), now))
        self._values["next_album"].setText(render_album_schedule(album_schedule(snapshot, now), now))

    def retranslate(self) -> None:
        for label, key in self._static_labels:
            label.setText(tr(key))


class ProgressView(QWidget):
    """Own the checkable account progress list and selected account details card."""

    account_check_requested = TypedSignal[str, bool]()
    all_check_requested = TypedSignal[bool]()
    unresolved_remove_requested = TypedSignal[str]()
    account_selected = TypedSignal[str]()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._accounts: dict[str, str] = {}
        self._participation = ParticipationState()
        self._snapshots: dict[str, UserRunSnapshot] = {}
        self._history: Mapping[str, AlbumProgress] = {}
        self._selected_key: str | None = None
        self._runtime_active = False
        self._editable = True
        self._now = time.monotonic()
        self._issues: tuple[AlbumIssue, ...] = ()
        self._row_order: tuple[str, ...] = ()
        self._unresolved_order: tuple[str, ...] = ()
        self.rows: dict[str, AccountRow] = {}
        self.unresolved_rows: list[UnresolvedRow] = []
        self._static_labels: list[tuple[QLabel, LiteralString]] = []
        self._build_ui()
        bind_theme(self)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        self.accounts_card = SimpleCardWidget(self)
        accounts_layout = QVBoxLayout(self.accounts_card)
        accounts_layout.setContentsMargins(16, 10, 16, 12)
        accounts_layout.setSpacing(8)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(10)
        title = StrongBodyLabel(self.accounts_card)
        self._static_labels.append((title, "album.page.accounts.title"))
        title_row.addWidget(title, 1, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.all_checkbox = CheckBox(self.accounts_card)
        self.all_checkbox.toggled.connect(self._on_all_toggled)
        title_row.addWidget(self.all_checkbox, 0, alignment=Qt.AlignmentFlag.AlignVCenter)
        accounts_layout.addLayout(title_row)

        self.accounts_hint = CaptionLabel(self.accounts_card)
        self.accounts_hint.setWordWrap(True)
        self.accounts_hint.setTextFormat(Qt.TextFormat.PlainText)
        set_label_color(self.accounts_hint, colors.TEXT_MUTED)
        accounts_layout.addWidget(self.accounts_hint)

        self.reward_banner = _RewardNotice(self.accounts_card)
        accounts_layout.addWidget(self.reward_banner)

        self._header = QWidget(self.accounts_card)
        self._header.setObjectName("albumAccountsHeader")
        header_layout = QGridLayout(self._header)
        header_layout.setContentsMargins(11, 0, 11, 2)
        header_layout.setHorizontalSpacing(10)
        header_layout.setVerticalSpacing(0)
        spacer = QWidget(self._header)
        spacer.setFixedWidth(_CHECKBOX_COLUMN_WIDTH)
        header_layout.setColumnMinimumWidth(0, _CHECKBOX_COLUMN_WIDTH)
        header_layout.addWidget(spacer, 0, 0)
        column_keys: tuple[LiteralString, ...] = (
            "album.page.accounts.column.account",
            "album.page.accounts.column.task",
            "album.page.accounts.column.energy",
            "album.page.accounts.column.gold",
            "album.page.accounts.column.stickers",
            "album.page.accounts.column.next_paint",
            "album.page.accounts.column.next_album",
        )
        for index, key in enumerate(column_keys, start=1):
            label = CaptionLabel(self._header)
            label.setText(tr(key))
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setMinimumWidth(0)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            set_label_color(label, colors.TEXT_MUTED)
            self._static_labels.append((label, key))
            header_layout.addWidget(label, 0, index, alignment=Qt.AlignmentFlag.AlignVCenter)
            header_layout.setColumnStretch(index, _COLUMN_STRETCH[index])
        header_layout.setColumnStretch(0, 0)
        accounts_layout.addWidget(self._header)

        self.empty_label = CaptionLabel(self.accounts_card)
        self.empty_label.setWordWrap(True)
        self.empty_label.setTextFormat(Qt.TextFormat.PlainText)
        set_label_color(self.empty_label, colors.TEXT_MUTED)
        accounts_layout.addWidget(self.empty_label)

        self._rows_host = QWidget(self.accounts_card)
        self.rows_layout = QVBoxLayout(self._rows_host)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(4)
        accounts_layout.addWidget(self._rows_host)

        self._unresolved_host = QWidget(self.accounts_card)
        unresolved_layout = QVBoxLayout(self._unresolved_host)
        unresolved_layout.setContentsMargins(0, 2, 0, 0)
        unresolved_layout.setSpacing(6)
        self.unresolved_hint = CaptionLabel(self._unresolved_host)
        self.unresolved_hint.setWordWrap(True)
        self.unresolved_hint.setTextFormat(Qt.TextFormat.PlainText)
        set_label_color(self.unresolved_hint, colors.BANNERS["warning"].fg)
        self._static_labels.append((self.unresolved_hint, "album.page.accounts.unresolved_hint"))
        unresolved_layout.addWidget(self.unresolved_hint)
        self.unresolved_layout = QVBoxLayout()
        self.unresolved_layout.setContentsMargins(0, 0, 0, 0)
        self.unresolved_layout.setSpacing(4)
        unresolved_layout.addLayout(self.unresolved_layout)
        accounts_layout.addWidget(self._unresolved_host)

        self.accounts_feedback = ErrorLabel()
        self.accounts_feedback.setObjectName("albumAccountsFeedback")
        set_label_color(self.accounts_feedback, colors.ERROR_ACCENT)
        accounts_layout.addWidget(self.accounts_feedback)
        root.addWidget(self.accounts_card)

        self.details_card = SimpleCardWidget(self)
        details_layout = QVBoxLayout(self.details_card)
        details_layout.setContentsMargins(16, 10, 16, 12)
        details_layout.setSpacing(10)
        details_title = StrongBodyLabel(self.details_card)
        self._static_labels.append((details_title, "album.page.details.title"))
        details_layout.addWidget(details_title)
        self._details_divider = QFrame(self.details_card)
        self._details_divider.setObjectName("albumDetailsDivider")
        self._details_divider.setFixedHeight(1)
        details_layout.addWidget(self._details_divider)
        self.details = AccountDetails(self.details_card)
        details_layout.addWidget(self.details)
        root.addWidget(self.details_card)

    def _on_all_toggled(self, checked: bool) -> None:
        self.all_check_requested.emit(bool(checked))

    def refresh(
        self,
        *,
        accounts: Mapping[str, str],
        participation: ParticipationState,
        snapshots: Mapping[str, UserRunSnapshot],
        history: Mapping[str, AlbumProgress],
        selected_key: str | None,
        runtime_active: bool,
        editable: bool,
        now: float | None = None,
    ) -> None:
        self._accounts = {str(key): str(identifier) for key, identifier in accounts.items()}
        self._participation = participation
        self._snapshots = dict(snapshots)
        self._history = history
        self._selected_key = selected_key
        self._runtime_active = bool(runtime_active)
        self._editable = bool(editable)
        self._now = time.monotonic() if now is None else now
        self._sync_rows()
        self._render_rows()
        self._render_unresolved()
        self._render_details()

    def _sync_rows(self) -> None:
        keys = tuple(self._accounts)
        if keys == self._row_order:
            return
        while (item := self.rows_layout.takeAt(0)) is not None:
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.rows.clear()
        for key in keys:
            row = AccountRow(key, self._rows_host)
            row.clicked.connect(self.account_selected.emit)
            row.check_toggled.connect(self.account_check_requested.emit)
            self.rows[key] = row
            self.rows_layout.addWidget(row)
        self._row_order = keys

    def _assets(self, key: str) -> tuple[AlbumProgress | None, bool]:
        snapshot = self._snapshots.get(key)
        if snapshot is not None and snapshot.album_status is AlbumStatus.NOT_JOINED:
            return None, False
        live = snapshot.album if snapshot is not None else None
        if snapshot is not None and (
            snapshot.phase in (RunPhase.ERROR, RunPhase.STOPPED) or snapshot.album_status is AlbumStatus.ERROR
        ):
            live = None
        if live is None or not self._runtime_active:
            history = self._history.get(key)
            if history is not None:
                return history, True
        return live, False

    def selected_assets(self) -> tuple[AlbumProgress | None, bool]:
        if self._selected_key is None:
            return None, False
        return self._assets(self._selected_key)

    def _render_rows(self) -> None:
        mode_all = self._participation.mode == "all"
        selected_keys = self._participation.selected_keys
        with QSignalBlocker(self.all_checkbox):
            self.all_checkbox.setChecked(mode_all)
        self.all_checkbox.setEnabled(self._editable)
        self.all_checkbox.setText(tr("album.page.accounts.all"))
        self.all_checkbox.setToolTip(tr("album.page.accounts.all_tooltip"))
        hint_key: LiteralString = "album.page.accounts.hint.all" if mode_all else "album.page.accounts.hint.specified"
        self.accounts_hint.setText(tr(hint_key))
        has_accounts = bool(self._accounts)
        self._header.setVisible(has_accounts)
        self.empty_label.setVisible(not has_accounts)
        if not has_accounts:
            self.empty_label.setText(tr("album.page.accounts.empty"))
        stale = not self._runtime_active
        none_text = tr("album.page.value.none")
        for key, row in self.rows.items():
            identifier = self._accounts[key]
            snapshot = self._snapshots.get(key)
            display_name = identifier or tr("album.page.account.unnamed")
            album, historical = self._assets(key)
            task = none_text if historical and snapshot is None else render_task(snapshot, stale=stale)
            energy = f"{album.energy} / {album.capacity}" if album is not None else none_text
            gold = str(album.gold) if album is not None else none_text
            stickers = f"{album.placed} / {STICKER_TOTAL}" if album is not None else none_text
            if snapshot is None or stale:
                next_paint = next_album = none_text
            else:
                next_paint = render_paint_schedule(paint_schedule(snapshot, self._now), self._now)
                next_album = render_album_schedule(album_schedule(snapshot, self._now), self._now)
            row.set_content(
                identifier=display_name,
                task=task,
                historical=historical,
                reward_limit_copies=album.copies if album is not None and album.copies >= _REWARD_LIMIT else None,
                energy=energy,
                gold=gold,
                stickers=stickers,
                next_paint=next_paint,
                next_album=next_album,
                checked=True if mode_all else key in selected_keys,
                check_enabled=self._editable and not mode_all,
                check_tooltip=tr("album.page.accounts.checkbox_tooltip"),
                selected=key == self._selected_key,
            )

    def _render_unresolved(self) -> None:
        identifiers = self._participation.unresolved
        if identifiers != self._unresolved_order:
            while (item := self.unresolved_layout.takeAt(0)) is not None:
                widget = item.widget()
                if widget is not None:
                    widget.setParent(None)
                    widget.deleteLater()
            self.unresolved_rows.clear()
            for identifier in identifiers:
                row = UnresolvedRow(identifier, self._unresolved_host)
                row.remove_requested.connect(self.unresolved_remove_requested.emit)
                self.unresolved_rows.append(row)
                self.unresolved_layout.addWidget(row)
            self._unresolved_order = identifiers
        for row in self.unresolved_rows:
            row.button.setEnabled(self._editable)
        self._unresolved_host.setVisible(bool(identifiers))

    def _render_details(self) -> None:
        if not self._accounts:
            self.details.show_message(tr("album.page.details.no_accounts"))
            return
        if self._selected_key is None or self._selected_key not in self._accounts:
            self.details.show_message(tr("album.page.details.select_account"))
            return
        identifier = self._accounts[self._selected_key]
        snapshot = self._snapshots.get(self._selected_key)
        album, historical = self.selected_assets()
        if snapshot is None and album is None:
            self.details.show_message(tr("album.page.details.waiting"))
            return
        mode_all = self._participation.mode == "all"
        participating = mode_all or self._selected_key in self._participation.selected_keys
        self.details.render_snapshot(
            identifier,
            snapshot,
            album,
            self._now,
            historical=historical,
            runtime_active=self._runtime_active,
            participation_mode="all" if mode_all else "specified",
            participating=participating,
        )

    def update_clock(self, now: float | None = None) -> None:
        album, _ = self.selected_assets()
        if album is not None:
            self.details.update_estimate(album)
        if not self._runtime_active:
            return
        self._now = time.monotonic() if now is None else now
        for key, row in self.rows.items():
            snapshot = self._snapshots.get(key)
            if snapshot is None:
                continue
            row.update_times(
                render_paint_schedule(paint_schedule(snapshot, self._now), self._now),
                render_album_schedule(album_schedule(snapshot, self._now), self._now),
            )
        if self._selected_key is not None and self._selected_key in self._accounts:
            snapshot = self._snapshots.get(self._selected_key)
            if snapshot is not None:
                self.details.update_times(snapshot, self._now)

    def set_issues(self, issues: tuple[AlbumIssue, ...]) -> None:
        self._issues = tuple(issues)
        self._render_issues()

    def _render_issues(self) -> None:
        unresolved = set(self._participation.unresolved)
        visible_issues = [
            issue
            for issue in self._issues
            if not (
                issue.text.key == "album.page.error.missing_account"
                and dict(issue.text.params).get("identifier") in unresolved
            )
        ]
        if visible_issues:
            self.accounts_feedback.setText("\n".join(issue.text.resolve() for issue in visible_issues))
            self.accounts_feedback.show()
        else:
            self.accounts_feedback.clear()
            self.accounts_feedback.hide()

    def _translate_static(self) -> None:
        self.reward_banner.label.setText(tr("album.page.accounts.rewards", limit=_REWARD_LIMIT))
        for label, key in self._static_labels:
            label.setText(tr(key))
        self.details.retranslate()

    def retranslate(self) -> None:
        self._translate_static()
        for row in self.unresolved_rows:
            row.retranslate()
        self._render_rows()
        self._render_unresolved()
        self._render_details()
        self._render_issues()

    def _apply_theme(self, theme: ThemeContext) -> None:
        line = theme.color(colors.DIVIDER_SUBTLE)
        self._details_divider.setStyleSheet(f"QFrame#albumDetailsDivider {{ background-color: {line}; border: none; }}")
