from collections.abc import Callable
from datetime import UTC, datetime
from html import escape
from time import monotonic
from typing import override

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer, Slot
from PySide6.QtGui import QColor, QFont, QHideEvent, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QSizePolicy,
    QSplitter,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    FluentIcon,
    PushButton,
    SmoothScrollArea,
    StrongBodyLabel,
    TableWidget,
    TransparentPushButton,
    getFont,
)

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


_ACCOUNT_FIELDS: tuple[_Field, ...] = (
    _Field.LEVEL,
    _Field.LIFETIME,
    _Field.DROPLETS,
    _Field.OBSERVED,
    _Field.MEASURED,
    _Field.ESTIMATE,
    _Field.MINIMUM,
    _Field.FULL,
)

_RUN_FIELDS: tuple[_Field, ...] = (
    _Field.ACTION,
    _Field.NEXT,
    _Field.BATCHES,
    _Field.PIXELS,
    _Field.LAST_PIXELS,
    _Field.LAST_AT,
    _Field.PURCHASES,
    _Field.RETRIES,
)

_TABULAR_FIELDS: frozenset[_Field] = frozenset(
    {
        _Field.LEVEL,
        _Field.LIFETIME,
        _Field.DROPLETS,
        _Field.OBSERVED,
        _Field.MEASURED,
        _Field.ESTIMATE,
        _Field.MINIMUM,
        _Field.FULL,
        _Field.NEXT,
        _Field.BATCHES,
        _Field.PIXELS,
        _Field.LAST_PIXELS,
        _Field.LAST_AT,
        _Field.PURCHASES,
        _Field.RETRIES,
    }
)

_NUMERIC_COLUMNS: frozenset[int] = frozenset({3, 4, 5})
_TABULAR_COLUMNS: frozenset[int] = frozenset({2, 3, 4, 5})
_COLUMN_SPECS: tuple[tuple[int, int], ...] = ((10, 3), (8, 2), (11, 2), (5, 1), (5, 1), (5, 1))
_SUMMARY_STRETCH: tuple[int, ...] = (4, 3, 3, 3, 5)
_SUMMARY_TONES: tuple[colors.SemanticTone, ...] = ("info", "warning", "error")


def _tabular_font(font: QFont) -> QFont:
    updated = QFont(font)
    updated.setFeature(QFont.Tag("tnum"), 1)
    return updated


def _tone(snapshot: PaintSnapshot | None) -> colors.SemanticTone:
    if snapshot:
        if snapshot.phase is PaintPhase.FAILED:
            return "error"
        if snapshot.phase in (PaintPhase.RUNNING, PaintPhase.STARTING):
            return "info"
        if snapshot.phase in (PaintPhase.WAITING, PaintPhase.QUEUED):
            return "warning"
        if snapshot.phase is PaintPhase.FINISHED:
            return "success"
    return "neutral"


def _phase_rank(snapshot: PaintSnapshot | None) -> int:
    if not snapshot:
        return 7
    order = {
        PaintPhase.FAILED: 0,
        PaintPhase.RUNNING: 1,
        PaintPhase.STARTING: 2,
        PaintPhase.WAITING: 3,
        PaintPhase.QUEUED: 4,
        PaintPhase.FINISHED: 5,
        PaintPhase.STOPPED: 6,
    }
    return order[snapshot.phase]


def _action(snapshot: PaintSnapshot | None) -> str:
    if not snapshot:
        return tr("progress.idle")
    return tr((snapshot.operation or snapshot.reason or snapshot.phase).tr_key())


def _marker(account: AccountStatus) -> str:
    if account.resources and account.resources.pending:
        return tr("progress.historical_pending") if account.historical else tr("progress.pending")
    return tr("progress.historical") if account.historical else ""


def _marker_hint(account: AccountStatus) -> str:
    if account.resources and account.resources.pending:
        return tr("progress.pending_hint")
    if account.historical:
        return tr("progress.historical_hint")
    return ""


def _balance(account: AccountStatus) -> str:
    if not account.resources:
        return UNKNOWN
    charges = account.resources.observation.charges
    return f"{amount(charges.count)} / {charges.max:,}"


class _Text(BodyLabel):
    """One plain-text line that never enlarges the surrounding layout."""

    def __init__(self, parent: QWidget, *, selectable: bool = False, fit_content: bool = False) -> None:
        super().__init__(parent)
        self._fit_content = fit_content
        self.setSizePolicy(
            QSizePolicy.Policy.Maximum if fit_content else QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )
        self.setTextFormat(Qt.TextFormat.PlainText)
        if selectable:
            self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._full = ""

    def set_fit_content(self, fit_content: bool) -> None:
        if self._fit_content != fit_content:
            self._fit_content = fit_content
            self.setSizePolicy(
                QSizePolicy.Policy.Maximum if fit_content else QSizePolicy.Policy.Ignored,
                QSizePolicy.Policy.Fixed,
            )
            self.updateGeometry()

    def display(self, text: str) -> None:
        if self._full != text:
            self._full = text
            self.setAccessibleName(text)
            if self._fit_content:
                self.updateGeometry()
            self._fit()

    def _fit(self) -> None:
        width = self.contentsRect().width()
        shown = (
            self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, width) if width > 0 else self._full
        )
        self.setText(shown)
        self.setToolTip(f"<qt>{escape(self._full)}</qt>" if shown != self._full else "")

    @override
    def sizeHint(self) -> QSize:
        base = super().sizeHint()
        if not self._fit_content:
            return base
        margins = self.contentsMargins()
        width = self.fontMetrics().horizontalAdvance(self._full) + margins.left() + margins.right() + 4
        return QSize(min(width, self.maximumWidth()), base.height())

    @override
    def minimumSizeHint(self) -> QSize:
        base = super().minimumSizeHint()
        return QSize(0, base.height())

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit()


class _Metric(QWidget):
    def __init__(
        self, parent: QWidget, *, large: bool = False, selectable: bool = False, tabular: bool = False
    ) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2 if not large else 1)
        self.caption = _Text(self)
        self.caption.setFont(getFont(12))
        set_label_color(self.caption, colors.TEXT_MUTED)
        self.value = _Text(self, selectable=selectable)
        font = getFont(21) if large else self.value.font()
        if tabular or large:
            font = _tabular_font(font)
        self.value.setFont(font)
        layout.addWidget(self.caption)
        layout.addWidget(self.value)


class PaintStatusPage(QWidget):
    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        on_open_config: Callable[[], None] | None = None,
        on_open_logs: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_open_config = on_open_config
        self._on_open_logs = on_open_logs
        self._source_accounts: dict[str, AccountStatus] = {}
        self._accounts: list[AccountStatus] = []
        self._rows: dict[str, int] = {}
        self._sort_column: int | None = None
        self._sort_order = Qt.SortOrder.AscendingOrder
        self._user_resized_columns = False
        self._fitting_columns = False
        self._user_resized_splitter = False
        self._timer = QTimer(self, interval=1000)
        self._timer.timeout.connect(self._tick)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self._summary = QFrame(self)
        self._summary.setObjectName("paintSummary")
        overview = QHBoxLayout(self._summary)
        overview.setContentsMargins(16, 10, 16, 10)
        overview.setSpacing(12)
        self._totals = [_Metric(self._summary, large=True) for _ in range(5)]
        for metric, stretch in zip(self._totals, _SUMMARY_STRETCH, strict=True):
            overview.addWidget(metric, stretch)
        layout.addWidget(self._summary)

        self._empty = QWidget(self)
        empty_layout = QVBoxLayout(self._empty)
        empty_layout.setContentsMargins(24, 24, 24, 24)
        empty_layout.setSpacing(12)
        empty_layout.addStretch(1)
        self._empty_label = StrongBodyLabel(self._empty)
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setWordWrap(True)
        empty_layout.addWidget(self._empty_label)
        self._open_config_btn = PushButton(FluentIcon.SETTING, "", self._empty)
        if on_open_config is not None:
            self._open_config_btn.clicked.connect(on_open_config)
        else:
            self._open_config_btn.hide()
        empty_layout.addWidget(self._open_config_btn, alignment=Qt.AlignmentFlag.AlignCenter)
        empty_layout.addStretch(1)
        layout.addWidget(self._empty, 1)

        self._splitter = QSplitter(Qt.Orientation.Vertical, self)
        self._splitter.setObjectName("paintSplitter")
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setHandleWidth(8)
        self._splitter.splitterMoved.connect(self._on_splitter_moved)

        self._table = TableWidget(self._splitter)
        self._table.setColumnCount(6)
        self._table.verticalHeader().hide()
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setMinimumSectionSize(56)
        header.setStretchLastSection(False)
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(False)
        header.sectionResized.connect(self._on_column_resized)
        header.sectionClicked.connect(self._toggle_sort)
        self._table.setBorderVisible(True)
        self._table.setBorderRadius(8)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setWordWrap(False)
        self._table.setMinimumHeight(110)
        self._table.setTabKeyNavigation(False)
        self._table.currentCellChanged.connect(self._selected)
        self._table.itemSelectionChanged.connect(self._ensure_row_selected)
        self._tabular_cell_font = _tabular_font(self._table.font())
        self.setFocusProxy(self._table)
        self._splitter.addWidget(self._table)

        self._details = QFrame(self._splitter)
        self._details.setObjectName("paintDetails")
        self._details.setMinimumHeight(140)
        details = QVBoxLayout(self._details)
        details.setContentsMargins(16, 12, 16, 12)
        details.setSpacing(10)
        self._heading = QGridLayout()
        self._heading.setContentsMargins(0, 0, 0, 0)
        self._heading.setHorizontalSpacing(10)
        self._heading.setVerticalSpacing(4)
        self._title = _Text(self._details, selectable=True)
        self._title.setFont(getFont(17))
        self._identity = _Text(self._details, selectable=True, fit_content=True)
        set_label_color(self._identity, colors.TEXT_MUTED)
        self._badges = QWidget(self._details)
        badges_layout = QHBoxLayout(self._badges)
        badges_layout.setContentsMargins(0, 0, 0, 0)
        badges_layout.setSpacing(6)
        self._logs_btn = TransparentPushButton(FluentIcon.DOCUMENT, "", self._badges)
        self._logs_btn.setFixedHeight(24)
        self._logs_btn.setFont(getFont(12))
        if on_open_logs is not None:
            self._logs_btn.clicked.connect(on_open_logs)
        self._logs_btn.hide()
        self._freshness = StatusPill(self._badges, show_dot=False)
        self._freshness.hide()
        self._phase = StatusPill(self._badges, show_dot=True)
        badges_layout.addWidget(self._logs_btn)
        badges_layout.addWidget(self._freshness)
        badges_layout.addWidget(self._phase)
        self._heading.addWidget(self._title, 0, 0)
        self._heading.addWidget(self._badges, 0, 2)
        self._heading.setColumnStretch(0, 1)
        details.addLayout(self._heading)

        self._scroll = SmoothScrollArea(self._details)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        self._scroll.setWidget(content)
        self._scroll.enableTransparentBackground()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 8, 0)
        content_layout.setSpacing(10)
        self._account_grid = QGridLayout()
        self._account_grid.setContentsMargins(0, 0, 0, 0)
        self._account_grid.setSpacing(10)
        self._section_divider = QFrame(content)
        self._section_divider.setObjectName("paintDetailsDivider")
        self._section_divider.setFixedHeight(1)
        self._run_grid = QGridLayout()
        self._run_grid.setContentsMargins(0, 0, 0, 0)
        self._run_grid.setSpacing(10)
        content_layout.addLayout(self._account_grid)
        content_layout.addWidget(self._section_divider)
        content_layout.addLayout(self._run_grid)
        content_layout.addStretch(1)
        self._fields = {field: _Metric(content, selectable=True, tabular=field in _TABULAR_FIELDS) for field in _Field}
        self._columns = 0
        details.addWidget(self._scroll)
        self._splitter.addWidget(self._details)
        self._splitter.setStretchFactor(0, 1)
        self._splitter.setStretchFactor(1, 0)
        layout.addWidget(self._splitter, 1)

        self.retranslate()
        self.set_accounts([])
        bind_theme(self)

    def _apply_theme(self, theme: ThemeContext) -> None:
        background = theme.choose("rgba(255,255,255,0.65)", "rgba(255,255,255,0.045)")
        handle_hover = theme.color(colors.DIVIDER)
        self.setStyleSheet(
            "QFrame#paintSummary, QFrame#paintDetails {"
            f"background: {background}; border: 1px solid {theme.color(colors.BORDER_SUBTLE)}; border-radius: 8px; }}"
            f"QFrame#paintDetailsDivider {{ background: {theme.color(colors.DIVIDER)}; border: none; }}"
            "QSplitter#paintSplitter::handle { background: transparent; }"
            f"QSplitter#paintSplitter::handle:hover {{ background: {handle_hover}; border-radius: 3px; }}"
        )
        for row, account in enumerate(self._accounts):
            self._color_row(row, account, theme)

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_columns()
        self._sync_splitter_sizes()

    def _sync_splitter_sizes(self) -> None:
        if self._user_resized_splitter or not self._splitter.isVisible():
            return
        total = self._splitter.height() - self._splitter.handleWidth()
        if total <= 0:
            return
        if self._columns == 4:
            # Give the 4-row details panel enough height to avoid micro-scrolling on standard screens.
            details_height = min(max(248, total * 46 // 100), max(140, total - 130))
        else:
            details_height = max(140, total // 2)
        table_height = max(110, total - details_height)
        self._splitter.setSizes([table_height, max(140, total - table_height)])

    @Slot(int, int)
    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        self._user_resized_splitter = True

    @Slot(int, int, int)
    def _on_column_resized(self, column: int, _old: int, _new: int) -> None:
        if not self._fitting_columns:
            self._user_resized_columns = True
        self._refresh_column_tooltips(column)

    def _fit_columns(self) -> None:
        width = self.width() - 4
        unit = max(17, self._table.fontMetrics().height())
        if not self._user_resized_columns:
            extra = max(0, width - 44 * unit)
            self._fitting_columns = True
            try:
                for column, (size, weight) in enumerate(_COLUMN_SPECS):
                    self._table.setColumnWidth(column, size * unit + extra * weight // 10)
            finally:
                self._fitting_columns = False
        columns = 4 if width >= unit * 40 else 2 if width >= unit * 20 else 1
        if columns == 4:
            self._identity.setMaximumWidth(max(120, width * 38 // 100))
        else:
            self._identity.setMaximumWidth(16777215)
        if columns != self._columns:
            self._columns = columns
            if columns == 4:
                self._identity.set_fit_content(True)
                self._heading.addWidget(self._identity, 0, 1)
                self._identity.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            else:
                self._identity.set_fit_content(False)
                self._heading.addWidget(self._identity, 1, 0, 1, 3)
                self._identity.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            for index, field in enumerate(_ACCOUNT_FIELDS):
                self._account_grid.addWidget(self._fields[field], *divmod(index, columns))
            for index, field in enumerate(_RUN_FIELDS):
                self._run_grid.addWidget(self._fields[field], *divmod(index, columns))

    def _sync_headers(self) -> None:
        labels = (
            tr("progress.account"),
            tr("progress.field.action"),
            tr("progress.field.measured"),
            tr("progress.field.droplets"),
            tr("progress.submitted"),
            tr("progress.field.next"),
        )
        self._table.setHorizontalHeaderLabels(list(labels))
        for column in range(len(labels)):
            item = self._table.horizontalHeaderItem(column)
            if item is not None:
                align = Qt.AlignmentFlag.AlignRight if column in _NUMERIC_COLUMNS else Qt.AlignmentFlag.AlignLeft
                item.setTextAlignment(align | Qt.AlignmentFlag.AlignVCenter)

    def retranslate(self) -> None:
        self._empty_label.setText(tr("progress.empty"))
        self._open_config_btn.setText(tr("progress.open_config"))
        self._logs_btn.setText(tr("progress.open_logs"))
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
        self._sync_headers()
        for field, metric in self._fields.items():
            metric.caption.display(tr(field.tr_key()))
        now = monotonic()
        if self._sort_column == 1:
            # Actions within a phase are ordered by their translated text.
            self._apply_accounts(self._current(), now, redraw=True)
        else:
            for row, account in enumerate(self._accounts):
                self._render_row(row, account, now)
            self._render_details()

    def _ordered(self, now: float) -> list[AccountStatus]:
        accounts = self._source_accounts.values()
        column = self._sort_column
        if column is None:
            return list(accounts)
        reverse = self._sort_order == Qt.SortOrder.DescendingOrder
        present: list[tuple[tuple[float, str], AccountStatus]] = []
        missing: list[AccountStatus] = []
        for account in accounts:
            key = self._sort_value(account, column, now)
            if key is None:
                missing.append(account)
            else:
                present.append((key, account))
        present.sort(key=lambda pair: pair[0], reverse=reverse)
        return [account for _, account in present] + missing

    @staticmethod
    def _sort_value(account: AccountStatus, column: int, now: float) -> tuple[float, str] | None:
        if column == 0:
            return (0.0, account.identifier.casefold()) if account.identifier else None
        if column == 1:
            return (float(_phase_rank(account.snapshot)), _action(account.snapshot).casefold())
        if column == 2:
            return (float(account.resources.observation.charges.count), "") if account.resources else None
        if column == 3:
            return (float(account.resources.observation.droplets), "") if account.resources else None
        if column == 4:
            return (float(account.snapshot.stats.pixels), "") if account.snapshot else None
        if column == 5:
            if account.snapshot and account.snapshot.deadline is not None:
                return (max(0.0, account.snapshot.deadline - now), "")
            return None
        return None

    @Slot(int)
    def _toggle_sort(self, column: int) -> None:
        header = self._table.horizontalHeader()
        if self._sort_column != column:
            self._sort_column = column
            self._sort_order = Qt.SortOrder.AscendingOrder
        elif self._sort_order == Qt.SortOrder.AscendingOrder:
            self._sort_order = Qt.SortOrder.DescendingOrder
        else:
            self._sort_column = None
        header.setSortIndicatorShown(self._sort_column is not None)
        if self._sort_column is not None:
            header.setSortIndicator(self._sort_column, self._sort_order)
        self._apply_accounts(self._current(), monotonic())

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
        # Updating an existing key preserves configuration order for ties and the unsorted view.
        self._source_accounts = {account.key: account for account in accounts}
        has_accounts = bool(accounts)
        self._empty.setVisible(not has_accounts)
        self._splitter.setVisible(has_accounts)
        self._table.setVisible(has_accounts)
        self._details.setVisible(has_accounts)
        self._apply_accounts(previous, monotonic(), redraw=True)
        self._render_summary()
        if has_accounts:
            if (root_layout := self.layout()) is not None:
                root_layout.activate()
            self._sync_splitter_sizes()
        self._sync_timer()

    def _apply_accounts(self, previous: AccountStatus | None, now: float, *, redraw: bool = False) -> None:
        old = self._accounts
        self._accounts = self._ordered(now)
        self._rows = {account.key: row for row, account in enumerate(self._accounts)}
        target = self._rows.get(previous.key) if previous is not None else None
        if target is None:
            # A fallback selection can occupy the same row as the account it replaced.
            self._scroll.verticalScrollBar().setValue(0)
            target = 0
        with QSignalBlocker(self._table):
            self._table.setRowCount(len(self._accounts))
            for row, account in enumerate(self._accounts):
                if redraw or old[row] is not account:
                    self._render_row(row, account, now)
            if self._accounts and (redraw or target != self._table.currentRow()):
                self._table.setCurrentCell(target, max(0, self._table.currentColumn()))
                self._table.selectRow(target)
        self._render_details()

    def update_account(self, account: AccountStatus) -> None:
        row = self._rows[account.key]
        old = self._accounts[row]
        self._source_accounts[account.key] = account
        now = monotonic()
        column = self._sort_column
        if column is not None and self._sort_value(old, column, now) != self._sort_value(account, column, now):
            self._apply_accounts(self._current(), now)
        else:
            self._accounts[row] = account
            self._render_row(row, account, now)
            if row == self._table.currentRow():
                self._render_details()
        self._render_summary()

    def _current(self) -> AccountStatus | None:
        row = self._table.currentRow()
        return self._accounts[row] if 0 <= row < len(self._accounts) else None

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
        for metric, total, tone in zip(self._totals[1:4], (running, waiting, failed), _SUMMARY_TONES, strict=True):
            set_label_color(metric.value, colors.PILLS[tone].fg if total > 0 else colors.TEXT_MUTED)

    def _cell(self, row: int, column: int) -> QTableWidgetItem:
        item = self._table.item(row, column)
        if item is None:
            item = QTableWidgetItem()
            align = Qt.AlignmentFlag.AlignRight if column in _NUMERIC_COLUMNS else Qt.AlignmentFlag.AlignLeft
            item.setTextAlignment(align | Qt.AlignmentFlag.AlignVCenter)
            if column in _TABULAR_COLUMNS:
                item.setFont(self._tabular_cell_font)
            self._table.setItem(row, column, item)
        return item

    def _sync_cell_tooltip(self, row: int, column: int) -> None:
        item = self._table.item(row, column)
        if item is None:
            return
        text = item.text()
        available = max(0, self._table.columnWidth(column) - 24)
        truncated = bool(text) and self._table.fontMetrics().horizontalAdvance(text) > available
        item.setToolTip(f"<qt>{escape(text)}</qt>" if truncated else "")

    def _refresh_column_tooltips(self, column: int) -> None:
        for row in range(self._table.rowCount()):
            self._sync_cell_tooltip(row, column)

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
            self._sync_cell_tooltip(row, column)
        self._color_row(row, account, current_theme())

    @Slot()
    def _ensure_row_selected(self) -> None:
        if self._accounts and not self._table.selectedItems():
            row = self._table.currentRow()
            if row >= 0:
                with QSignalBlocker(self._table):
                    self._table.selectRow(row)

    @Slot(int, int, int, int)
    def _selected(self, row: int, _column: int, previous: int, _previous_column: int) -> None:
        if row != previous:
            self._scroll.verticalScrollBar().setValue(0)
            self._render_details()

    def _render_details(self) -> None:
        if not (account := self._current()):
            return
        snapshot = account.snapshot
        stats = snapshot.stats if snapshot else None
        observation = account.resources.observation if account.resources else None
        self._title.display(account.identifier or UNKNOWN)
        self._identity.setVisible(observation is not None)
        self._identity.display(f"{observation.name} · #{observation.id}" if observation else "")
        self._logs_btn.setVisible(
            self._on_open_logs is not None and snapshot is not None and snapshot.phase is PaintPhase.FAILED
        )
        marker = _marker(account)
        self._freshness.setVisible(bool(marker))
        if marker:
            self._freshness.label.setText(marker)
            self._freshness.set_tone("warning" if account.resources and account.resources.pending else "neutral")
            self._freshness.setToolTip(_marker_hint(account))
        else:
            self._freshness.setToolTip("")
        self._phase.label.setText(tr(snapshot.phase.tr_key()) if snapshot else tr("progress.idle"))
        self._phase.set_tone(_tone(snapshot))
        self._fields[_Field.MEASURED].caption.display(tr(_Field.MEASURED.tr_key()))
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
                self._sync_cell_tooltip(row, 5)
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
