from datetime import UTC, datetime
from html import escape
from time import monotonic
from typing import override

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Slot
from PySide6.QtGui import QColor, QHideEvent, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QSizePolicy,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import BodyLabel, SmoothScrollArea, StrongBodyLabel, TableWidget, getFont

from app.i18n import TranslatableEnum, tr
lazy from app.wplace.progress import PaintPhase, PaintSnapshot

from ..theme import ThemeContext, bind_theme, colors, current_theme, set_label_color
from ..widgets import StatusPill
from .estimates import UNKNOWN, amount, countdown, estimate, local_time
from .model import AccountStatus


class _Field(TranslatableEnum, tr_prefix="progress.field"):
    LEVEL = "level"
    LIFETIME = "lifetime"
    DROPLETS = "droplets"
    OBSERVED = "observed"
    MEASURED = "measured"
    ESTIMATE = "estimate"
    MINIMUM = "minimum"
    FULL = "full"
    BATCHES = "batches"
    PIXELS = "pixels"
    LAST_PIXELS = "last_pixels"
    LAST_AT = "last_at"
    PURCHASES = "purchases"
    RETRIES = "retries"
    ACTION = "action"
    NEXT = "next"


def _tone(snapshot: PaintSnapshot | None) -> colors.SemanticTone:
    if snapshot:
        if snapshot.phase is PaintPhase.FAILED:
            return "error"
        if snapshot.phase in (PaintPhase.RUNNING, PaintPhase.STARTING):
            return "info"
        if snapshot.phase is PaintPhase.WAITING:
            return "warning"
        if snapshot.phase is PaintPhase.FINISHED:
            return "success"
    return "neutral"


def _action(snapshot: PaintSnapshot | None) -> str:
    if not snapshot:
        return tr("progress.idle")
    return tr((snapshot.operation or snapshot.reason or snapshot.phase).tr_key())


def _marker(account: AccountStatus) -> str:
    if account.resources and account.resources.pending:
        return tr("progress.historical_pending") if account.historical else tr("progress.pending")
    return tr("progress.historical") if account.historical else ""


def _balance(account: AccountStatus) -> str:
    if not account.resources:
        return UNKNOWN
    charges = account.resources.observation.charges
    return f"{amount(charges.count)} / {charges.max:,}"


class _Text(BodyLabel):
    """One plain-text line that never enlarges the surrounding layout."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self._full = ""

    def display(self, text: str) -> None:
        if self._full != text:
            self._full = text
            self.setAccessibleName(text)
            self._fit()

    def _fit(self) -> None:
        shown = self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, self.contentsRect().width())
        self.setText(shown)
        self.setToolTip(f"<qt>{escape(self._full)}</qt>" if shown != self._full else "")

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit()


class _Metric(QWidget):
    def __init__(self, parent: QWidget, *, large: bool = False) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(1)
        self.caption = _Text(self)
        self.caption.setFont(getFont(12))
        set_label_color(self.caption, colors.TEXT_MUTED)
        self.value = _Text(self)
        if large:
            self.value.setFont(getFont(21))
        layout.addWidget(self.caption)
        layout.addWidget(self.value)


class PaintStatusPage(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._accounts: list[AccountStatus] = []
        self._rows: dict[str, int] = {}
        self._timer = QTimer(self, interval=1000)
        self._timer.timeout.connect(self._tick)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self._summary = QFrame(self)
        self._summary.setObjectName("paintSummary")
        overview = QHBoxLayout(self._summary)
        overview.setContentsMargins(16, 10, 16, 10)
        self._totals = [_Metric(self._summary, large=True) for _ in range(5)]
        for metric in self._totals:
            overview.addWidget(metric, 1)
        for metric, tone in zip(self._totals[1:4], ("info", "warning", "error"), strict=True):
            set_label_color(metric.value, colors.PILLS[tone].fg)
        layout.addWidget(self._summary)

        self._empty = StrongBodyLabel(self)
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty.setWordWrap(True)
        layout.addWidget(self._empty, 1)
        self._table = TableWidget(self)
        self._table.setColumnCount(6)
        self._table.verticalHeader().hide()
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self._table.setBorderVisible(True)
        self._table.setBorderRadius(8)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setWordWrap(False)
        self._table.setMinimumHeight(100)
        self._table.setTabKeyNavigation(False)
        self._table.currentCellChanged.connect(self._selected)
        self.setFocusProxy(self._table)
        layout.addWidget(self._table, 1)

        self._details = QFrame(self)
        self._details.setObjectName("paintDetails")
        details = QVBoxLayout(self._details)
        details.setContentsMargins(16, 12, 16, 12)
        details.setSpacing(10)
        self._heading = QGridLayout()
        self._title = _Text(self._details)
        self._title.setFont(getFont(17))
        self._identity = _Text(self._details)
        set_label_color(self._identity, colors.TEXT_MUTED)
        self._phase = StatusPill(self._details, show_dot=True)
        self._heading.addWidget(self._title, 0, 0)
        self._heading.addWidget(self._phase, 0, 2)
        self._heading.setColumnStretch(0, 1)
        details.addLayout(self._heading)
        self._scroll = SmoothScrollArea(self._details)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        self._scroll.setWidget(content)
        self._scroll.enableTransparentBackground()
        self._grid = QGridLayout(content)
        self._grid.setContentsMargins(0, 0, 8, 0)
        self._grid.setSpacing(10)
        self._fields = {field: _Metric(content) for field in _Field}
        self._columns = 0
        details.addWidget(self._scroll)
        layout.addWidget(self._details, 1)
        self.retranslate()
        self.set_accounts([])
        bind_theme(self)

    def _apply_theme(self, theme: ThemeContext) -> None:
        background = theme.choose("rgba(255,255,255,0.65)", "rgba(255,255,255,0.045)")
        self.setStyleSheet(
            "QFrame#paintSummary, QFrame#paintDetails {"
            f"background: {background}; border: 1px solid {theme.color(colors.BORDER_SUBTLE)}; border-radius: 8px; }}"
        )
        for row, account in enumerate(self._accounts):
            self._color_row(row, account, theme)

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_columns()
        if self._table.currentRow() >= 0:
            self._table.scrollTo(self._table.currentIndex())

    def _fit_columns(self) -> None:
        width = self.width() - 4
        unit = max(17, self._table.fontMetrics().height())
        extra = max(0, width - 44 * unit)
        for column, (size, weight) in enumerate(((6, 3), (9, 2), (12, 2), (5, 1), (6, 1), (6, 1))):
            self._table.setColumnWidth(column, size * unit + extra * weight // 10)
        columns = 4 if width >= unit * 40 else 2 if width >= unit * 20 else 1
        if columns != self._columns:
            self._columns = columns
            if columns == 4:
                self._heading.setColumnStretch(1, 1)
                self._heading.addWidget(self._identity, 0, 1)
                self._identity.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            else:
                self._heading.setColumnStretch(1, 0)
                self._heading.addWidget(self._identity, 1, 0, 1, 3)
                self._identity.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            for index, metric in enumerate(self._fields.values()):
                self._grid.addWidget(metric, *divmod(index, columns))

    def retranslate(self) -> None:
        self._empty.setText(tr("progress.empty"))
        for metric, text in zip(
            self._totals,
            (
                tr("progress.accounts"),
                tr("progress.phase.running"),
                tr("progress.phase.waiting"),
                tr("progress.errors"),
                tr("progress.field.pixels"),
            ),
            strict=True,
        ):
            metric.caption.display(text)
        self._table.setHorizontalHeaderLabels(
            [
                tr("progress.account"),
                tr("progress.field.action"),
                tr("progress.field.measured"),
                tr("progress.field.droplets"),
                tr("progress.submitted"),
                tr("progress.field.next"),
            ]
        )
        for field, metric in self._fields.items():
            metric.caption.display(tr(field.tr_key()))
        now = monotonic()
        for row, account in enumerate(self._accounts):
            self._render_row(row, account, now)
        self._render_details()

    def set_accounts(self, accounts: list[AccountStatus], *, reloaded: bool = False) -> None:
        previous = self._current()
        if previous is not None and reloaded:
            # Reload recreates keys from position. Keep the selection only across an unambiguous name match.
            name = previous.identifier
            matches = [account for account in accounts if account.identifier == name]
            previous = (
                matches[0]
                if name and len(matches) == 1 and sum(a.identifier == name for a in self._accounts) == 1
                else None
            )
        self._accounts = accounts.copy()
        self._rows = {account.key: row for row, account in enumerate(accounts)}
        self._empty.setVisible(not accounts)
        self._table.setVisible(bool(accounts))
        self._details.setVisible(bool(accounts))
        with QSignalBlocker(self._table):
            self._table.setRowCount(len(accounts))
            now = monotonic()
            for row, account in enumerate(accounts):
                self._render_row(row, account, now)
            if accounts:
                self._table.setCurrentCell(self._rows.get(previous.key, 0) if previous else 0, 0)
        self._render_summary()
        self._render_details()
        self._sync_timer()

    def update_account(self, account: AccountStatus) -> None:
        row = self._rows[account.key]
        self._accounts[row] = account
        self._render_row(row, account, monotonic())
        self._render_summary()
        if row == self._table.currentRow():
            self._render_details()

    def _current(self) -> AccountStatus | None:
        row = self._table.currentRow()
        return self._accounts[row] if row >= 0 else None

    def _render_summary(self) -> None:
        running = waiting = failed = pixels = 0
        for account in self._accounts:
            if snapshot := account.snapshot:
                running += snapshot.phase in (PaintPhase.STARTING, PaintPhase.RUNNING)
                waiting += snapshot.phase in (PaintPhase.QUEUED, PaintPhase.WAITING)
                failed += snapshot.phase is PaintPhase.FAILED
                pixels += snapshot.stats.pixels
        totals = len(self._accounts), running, waiting, failed, pixels
        for metric, total in zip(self._totals, totals, strict=True):
            metric.value.display(f"{total:,}")

    def _cell(self, row: int, column: int) -> QTableWidgetItem:
        item = self._table.item(row, column)
        if item is None:
            item = QTableWidgetItem()
            self._table.setItem(row, column, item)
        return item

    def _color_row(self, row: int, account: AccountStatus, theme: ThemeContext) -> None:
        tone = _tone(account.snapshot)
        self._cell(row, 1).setForeground(QColor(theme.color(colors.PILLS[tone].fg)))
        resource_color = colors.TEXT_PRIMARY
        if account.resources and account.resources.pending:
            resource_color = colors.PILLS["warning"].fg
        elif account.historical:
            resource_color = colors.TEXT_MUTED
        self._cell(row, 2).setForeground(QColor(theme.color(resource_color)))

    def _render_row(self, row: int, account: AccountStatus, now: float) -> None:
        snapshot = account.snapshot
        marker = _marker(account)
        values = (
            account.identifier or UNKNOWN,
            _action(snapshot),
            f"{marker} · {_balance(account)}" if marker else _balance(account),
            f"{account.resources.observation.droplets:,}" if account.resources else UNKNOWN,
            f"{snapshot.stats.pixels:,}" if snapshot else UNKNOWN,
            countdown(snapshot.deadline, now) if snapshot else UNKNOWN,
        )
        for column, text in enumerate(values):
            item = self._cell(row, column)
            if text != item.text():
                item.setText(text)
                if column in (0, 2):
                    item.setToolTip(f"<qt>{escape(text)}</qt>")
        self._color_row(row, account, current_theme())

    @Slot(int, int, int, int)
    def _selected(self, row: int, _column: int, previous: int, _previous_column: int) -> None:
        if row != previous:
            self._render_details()

    def _render_details(self) -> None:
        if not (account := self._current()):
            return
        snapshot = account.snapshot
        stats = snapshot.stats if snapshot else None
        observation = account.resources.observation if account.resources else None
        self._title.display(account.identifier or UNKNOWN)
        self._identity.setVisible(observation is not None)
        self._identity.display(f"{observation.name}   #{observation.id}" if observation else "")
        self._phase.label.setText(tr(snapshot.phase.tr_key()) if snapshot else tr("progress.idle"))
        self._phase.set_tone(_tone(snapshot))
        marker = _marker(account)
        measured = tr("progress.field.measured")
        self._fields[_Field.MEASURED].caption.display(f"{marker} · {measured}" if marker else measured)
        threshold = tr("progress.field.minimum")
        if account.minimum is not None:
            threshold += f" ({account.minimum:,})"
        self._fields[_Field.MINIMUM].caption.display(threshold)
        self._fields[_Field.LEVEL].value.display(amount(observation.level) if observation else UNKNOWN)
        self._fields[_Field.LIFETIME].value.display(f"{observation.pixels_painted:,}" if observation else UNKNOWN)
        self._fields[_Field.DROPLETS].value.display(f"{observation.droplets:,}" if observation else UNKNOWN)
        self._fields[_Field.OBSERVED].value.display(local_time(observation.observed_at) if observation else UNKNOWN)
        self._fields[_Field.MEASURED].value.display(_balance(account))
        self._fields[_Field.BATCHES].value.display(f"{stats.batches:,}" if stats else UNKNOWN)
        self._fields[_Field.PIXELS].value.display(f"{stats.pixels:,}" if stats else UNKNOWN)
        self._fields[_Field.LAST_PIXELS].value.display(f"{stats.last_pixels:,}" if stats and stats.batches else UNKNOWN)
        self._fields[_Field.LAST_AT].value.display(local_time(stats.last_at) if stats else UNKNOWN)
        self._fields[_Field.PURCHASES].value.display(f"{stats.purchases:,}" if stats else UNKNOWN)
        self._fields[_Field.RETRIES].value.display(f"{stats.retries:,}" if stats else UNKNOWN)
        self._fields[_Field.ACTION].value.display(_action(snapshot))
        self._fields[_Field.NEXT].value.display(self._cell(self._table.currentRow(), 5).text())
        self._estimate(account)

    def _estimate(self, account: AccountStatus) -> None:
        balance, minimum, full = estimate(account.resources, account.minimum, datetime.now(UTC))
        self._fields[_Field.ESTIMATE].value.display(balance)
        self._fields[_Field.MINIMUM].value.display(minimum)
        self._fields[_Field.FULL].value.display(full)

    @Slot()
    def _tick(self) -> None:
        now = monotonic()
        for row, account in enumerate(self._accounts):
            if account.snapshot and account.snapshot.deadline is not None:
                text = countdown(account.snapshot.deadline, now)
                self._cell(row, 5).setText(text)
                if row == self._table.currentRow():
                    self._fields[_Field.NEXT].value.display(text)
        if account := self._current():
            self._estimate(account)

    def _sync_timer(self) -> None:
        if self._accounts and self.isVisible() and not self.window().isMinimized():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._sync_timer()
        if self._timer.isActive():
            self._tick()

    @override
    def hideEvent(self, event: QHideEvent) -> None:
        self._timer.stop()
        super().hideEvent(event)
