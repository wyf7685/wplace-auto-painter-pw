"""Fluent activity page for the limited-time Christmas Album integration."""

import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import LiteralString

from pydantic import ValidationError
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import (
    CaptionLabel,
    FluentIcon,
    PushButton,
    SmoothScrollArea,
    SubtitleLabel,
    TransparentPushButton,
)

from app.i18n import tr
from app.wplace.album import model as album_model
from app.wplace.album.config import AlbumConfig
from app.wplace.album.progress import AlbumProgress, UserRunSnapshot

from ..runtime import RunMode
from ..theme import colors, set_label_color
from ..widgets import NoticeBanner, retranslate_all
from .accounts import AlbumIssue, ParticipationState
from .feedback import FeedbackCard
from .progress import ProgressView, format_duration
from .settings import AlbumSettingsDraft, SettingsPanel, SettingsParse, purchase_explanation

__all__ = ["AlbumPage"]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _format_local_time(value: datetime) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


class AlbumPage(QWidget):
    """Complete activity editor and progress view for the Christmas Album.

    The page owns its draft state and emits user intent; configuration file I/O,
    navigation and runtime orchestration remain with the GUI coordinator.
    """

    once_requested = Signal()
    reload_requested = Signal()
    save_requested = Signal()
    combined_mode_requested = Signal()
    changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._accounts: dict[str, str] = {}
        self._participation = ParticipationState()
        self._settings = AlbumSettingsDraft()
        self._snapshots: dict[str, UserRunSnapshot] = {}
        self._history: dict[str, AlbumProgress] = {}
        self._selected_key: str | None = None
        self._run_mode: RunMode = "paint"
        self._busy = False
        self._runtime_active = False
        self._load_failed = False
        self._validation_visible = False
        self._settings_parse: SettingsParse = self._settings.parse()
        self._baseline: tuple[object, ...] = self._raw_state()
        self._build_ui()
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self.retranslate()
        self._refresh_interaction()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.scroll_area = SmoothScrollArea(self)
        self.scroll_area.setObjectName("AlbumPageScroll")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll_area.setFrameShape(SmoothScrollArea.Shape.NoFrame)
        self.scroll_area.setStyleSheet("QScrollArea#AlbumPageScroll { border: none; background: transparent; }")
        self.scroll_area.viewport().setStyleSheet("background: transparent;")
        root.addWidget(self.scroll_area)

        content = QWidget(self.scroll_area)
        content.setObjectName("AlbumPageContent")
        # Keep the account columns readable even with compact system fonts.
        content.setMinimumWidth(640)
        content.setStyleSheet("QWidget#AlbumPageContent { background: transparent; }")
        self.scroll_area.setWidget(content)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(2, 0, 10, 4)
        layout.setSpacing(10)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.header_card = QWidget(content)
        self.header_card.setObjectName("albumHeader")
        header_layout = QHBoxLayout(self.header_card)
        header_layout.setContentsMargins(2, 0, 2, 0)
        header_layout.setSpacing(12)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)
        self.title_label = SubtitleLabel(self.header_card)
        title_col.addWidget(self.title_label)
        self.activity_label = CaptionLabel(self.header_card)
        self.activity_label.setObjectName("albumActivitySummary")
        self.activity_label.setWordWrap(True)
        self.activity_label.setTextFormat(Qt.TextFormat.PlainText)
        self.activity_label.setMinimumWidth(0)
        set_label_color(self.activity_label, colors.TEXT_MUTED)
        title_col.addWidget(self.activity_label)
        header_layout.addLayout(title_col, 1)

        self.reload_button = TransparentPushButton(FluentIcon.SYNC, "", self.header_card)
        self.reload_button.setObjectName("albumReloadButton")
        self.save_button = PushButton(FluentIcon.SAVE, "", self.header_card)
        self.save_button.setObjectName("albumSaveButton")
        self.once_button = PushButton(FluentIcon.PLAY, "", self.header_card)
        self.once_button.setObjectName("albumOnceButton")
        header_layout.addWidget(self.reload_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        header_layout.addWidget(self.save_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        header_layout.addWidget(self.once_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.header_card)

        self.mode_banner = NoticeBanner("info", content)
        self.mode_banner.label.setTextFormat(Qt.TextFormat.PlainText)
        self.switch_combined_button = PushButton("", self.mode_banner)
        self.switch_combined_button.setObjectName("albumSwitchCombinedButton")
        self.switch_combined_button.clicked.connect(self._request_combined_mode)
        self.mode_banner.row.addWidget(self.switch_combined_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self.mode_banner.hide()
        layout.addWidget(self.mode_banner)

        self.runtime_banner = NoticeBanner("warning", content)
        self.runtime_banner.label.setTextFormat(Qt.TextFormat.PlainText)
        self.runtime_banner.hide()
        layout.addWidget(self.runtime_banner)

        self.error_banner = NoticeBanner("error", content)
        self.error_banner.label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_banner.hide()
        self.error_label = self.error_banner.label
        layout.addWidget(self.error_banner)

        self.settings_panel = SettingsPanel(self._settings, content)
        self.settings_panel.changed.connect(self._on_settings_changed)
        layout.addWidget(self.settings_panel)

        self.progress_view = ProgressView(content)
        self.progress_view.account_check_requested.connect(self._on_account_check)
        self.progress_view.all_check_requested.connect(self._on_all_check)
        self.progress_view.unresolved_remove_requested.connect(self._on_remove_unresolved)
        self.progress_view.account_selected.connect(self._select_account)
        layout.addWidget(self.progress_view)

        self.feedback_card = FeedbackCard(content)
        layout.addWidget(self.feedback_card)
        layout.addStretch(1)

        self.reload_button.clicked.connect(lambda: self.reload_requested.emit())
        self.save_button.clicked.connect(lambda: self.save_requested.emit())
        self.once_button.clicked.connect(lambda: self._request_once())

    def _request_once(self) -> None:
        if self._can_run_once():
            self.once_requested.emit()

    def _request_combined_mode(self) -> None:
        if not self._busy and not self._runtime_active and self._activity_active():
            self.combined_mode_requested.emit()

    def _raw_state(self) -> tuple[object, ...]:
        return (self._settings.raw_state(), self._participation.raw_state())

    def _participation_locked(self) -> bool:
        return self._busy or self._load_failed or self._runtime_active

    def _settings_editable(self) -> bool:
        return not self._busy and not self._load_failed

    def _activity_state(self, now: datetime) -> LiteralString:
        if now < album_model.START:
            return "upcoming"
        if now < album_model.END:
            return "active"
        return "ended"

    def _activity_active(self, now: datetime | None = None) -> bool:
        current = _utcnow() if now is None else now
        return album_model.START <= current < album_model.END

    def _can_run_once(self, now: datetime | None = None) -> bool:
        return not self._busy and not self._load_failed and not self._runtime_active and self._activity_active(now)

    def _refresh_activity(self, now: datetime | None = None) -> None:
        current = _utcnow() if now is None else now
        start, end = album_model.START, album_model.END
        state = self._activity_state(current)
        if state == "upcoming":
            self.activity_label.setText(
                tr(
                    "album.page.activity.upcoming",
                    start=_format_local_time(start),
                    remaining=format_duration((start - current).total_seconds()),
                )
            )
        elif state == "active":
            total_days = max(1, (end - start).days)
            day = min(total_days, max(1, (current - start).days + 1))
            self.activity_label.setText(
                tr(
                    "album.page.activity.active",
                    day=day,
                    days=total_days,
                    end=_format_local_time(end),
                    remaining=format_duration((end - current).total_seconds()),
                )
            )
        else:
            self.activity_label.setText(tr("album.page.activity.ended", end=_format_local_time(end)))
        self.once_button.setEnabled(self._can_run_once(current))
        show_mode_hint = self._run_mode == "paint" and not self._runtime_active and self._activity_active(current)
        self.mode_banner.setVisible(show_mode_hint)
        self.switch_combined_button.setEnabled(show_mode_hint and not self._busy)

    def _refresh_interaction(self) -> None:
        self.runtime_banner.setVisible(self._runtime_active)
        self.feedback_card.set_interaction(busy=self._busy, running=self._runtime_active)
        self.settings_panel.set_editable(self._settings_editable())
        self.reload_button.setEnabled(not self._busy)
        self.save_button.setEnabled(not self._busy and not self._load_failed)
        self._refresh_progress()
        self._refresh_activity()

    def _refresh_progress(self) -> None:
        editable = not self._participation_locked()
        self.progress_view.refresh(
            accounts=self._accounts,
            participation=self._participation,
            snapshots=self._snapshots,
            history=self._history,
            selected_key=self._selected_key,
            runtime_active=self._runtime_active,
            editable=editable,
        )

    def _ensure_selected_key(self) -> None:
        if self._selected_key in self._accounts:
            return
        self._selected_key = next(iter(self._accounts), None)

    def _update_explanation(self) -> None:
        if self._settings_parse.config is None:
            self.settings_panel.set_explanation(tr("album.page.explanation.invalid"))
            return
        has_account = self._selected_key in self._accounts
        album, historical = self.progress_view.selected_assets()
        lines = purchase_explanation(
            self._settings_parse.config,
            album,
            account_selected=has_account,
            historical=historical,
        )
        self.settings_panel.set_explanation("\n".join(lines))

    def _show_validation_from_cache(self) -> None:
        self.settings_panel.set_issues(self._settings_parse.issues)
        self.progress_view.set_issues(self._participation.issues())

    def _on_settings_changed(self) -> None:
        if not self._settings_editable():
            self.settings_panel.sync_controls()
            return
        self._settings_parse = self._settings.parse()
        if self._validation_visible:
            self._show_validation_from_cache()
        self._update_explanation()
        self.changed.emit()

    def _on_participation_edit(self, before: tuple[object, ...]) -> None:
        if self._validation_visible:
            self._show_validation_from_cache()
        self._refresh_progress()
        if self._participation.raw_state() != before:
            self._update_explanation()
            self.changed.emit()

    def _on_account_check(self, key: str, checked: bool) -> None:
        if self._participation_locked():
            self._refresh_progress()
            return
        before = self._participation.raw_state()
        self._participation.toggle_key(key, checked)
        self._on_participation_edit(before)

    def _on_all_check(self, checked: bool) -> None:
        if self._participation_locked():
            self._refresh_progress()
            return
        before = self._participation.raw_state()
        self._participation.set_all(checked)
        self._on_participation_edit(before)

    def _on_remove_unresolved(self, identifier: str) -> None:
        if self._participation_locked():
            self._refresh_progress()
            return
        before = self._participation.raw_state()
        self._participation.remove_unresolved(identifier)
        self._on_participation_edit(before)

    def _select_account(self, key: str) -> None:
        if key not in self._accounts:
            return
        if self._selected_key == key:
            return
        self._selected_key = key
        self._refresh_progress()
        self._update_explanation()

    def _tick(self) -> None:
        self._refresh_activity()
        self.progress_view.update_clock(time.monotonic())

    # Public contract -------------------------------------------------------

    def set_accounts(self, accounts: dict[str, str]) -> None:
        new_accounts = {str(key): str(identifier) for key, identifier in accounts.items()}
        for key in self._snapshots.keys() - new_accounts.keys():
            del self._snapshots[key]
        for key in self._history.keys() - new_accounts.keys():
            del self._history[key]
        self._accounts = new_accounts
        self._participation.set_accounts(new_accounts)
        self._ensure_selected_key()
        if self._validation_visible:
            self._show_validation_from_cache()
        self._refresh_progress()
        self._update_explanation()

    def rebind_accounts(self, accounts: dict[str, str]) -> None:
        old_accounts = self._accounts
        old_selected = self._selected_key
        old_identifier = old_accounts.get(old_selected) if old_selected is not None else None
        new_accounts = {str(key): str(identifier) for key, identifier in accounts.items()}
        # A users reload can reuse a draft key for an unrelated account.
        self._snapshots.clear()
        self._history.clear()
        self._participation.rebind(new_accounts)
        self._accounts = new_accounts
        if old_identifier is not None:
            matched = next(
                (key for key, identifier in new_accounts.items() if identifier == old_identifier),
                None,
            )
            if matched is not None:
                self._selected_key = matched
            elif old_selected in new_accounts:
                self._selected_key = old_selected
            else:
                self._selected_key = None
        elif old_selected in new_accounts:
            self._selected_key = old_selected
        else:
            self._selected_key = None
        self._ensure_selected_key()
        if self._validation_visible:
            self._show_validation_from_cache()
        self._refresh_progress()
        self._update_explanation()

    def load_config(self, config: AlbumConfig) -> None:
        self.settings_panel.load_config(config)
        self._participation.load(config.users)
        self._settings_parse = self._settings.parse()
        self._baseline = self._raw_state()
        self._validation_visible = False
        self.settings_panel.set_issues(())
        self.progress_view.set_issues(())
        self._ensure_selected_key()
        self._refresh_progress()
        self._update_explanation()

    def config(self) -> AlbumConfig:
        parse = self._settings.parse()
        self._settings_parse = parse
        account_issues = self._participation.issues()
        issues = (*parse.issues, *account_issues)
        if issues or parse.config is None:
            self._validation_visible = True
            self.settings_panel.set_issues(parse.issues)
            self.progress_view.set_issues(account_issues)
            self._update_explanation()
            message = "\n".join(issue.message() for issue in issues) or tr("album.page.error.invalid_config")
            raise ValueError(message)
        data = parse.config.model_dump()
        data["users"] = self._participation.to_users()
        try:
            config = AlbumConfig.model_validate(data)
        except ValidationError as exc:
            issue = AlbumIssue("album.page.error.invalid_config")
            self._validation_visible = True
            self.settings_panel.set_issues((issue,))
            self.progress_view.set_issues(())
            self._update_explanation()
            raise ValueError(issue.message()) from exc
        self._validation_visible = False
        self.settings_panel.set_issues(())
        self.progress_view.set_issues(())
        self._update_explanation()
        return config

    def is_dirty(self) -> bool:
        return self._raw_state() != self._baseline

    def mark_saved(self) -> None:
        self._baseline = self._raw_state()
        self._validation_visible = False
        self.settings_panel.set_issues(())
        self.progress_view.set_issues(())

    def set_run_mode(self, mode: RunMode) -> None:
        if self._run_mode == mode:
            return
        self._run_mode = mode
        self._refresh_activity()

    def set_runtime_active(self, active: bool) -> None:
        active = bool(active)
        if self._runtime_active == active:
            return
        self._runtime_active = active
        self._refresh_interaction()
        self._update_explanation()

    def set_busy(self, busy: bool) -> None:
        busy = bool(busy)
        if self._busy == busy:
            return
        self._busy = busy
        self._refresh_interaction()

    def set_load_failed(self, failed: bool) -> None:
        failed = bool(failed)
        if self._load_failed == failed:
            return
        self._load_failed = failed
        self._refresh_interaction()

    def set_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_banner.setVisible(bool(message))

    def set_history(self, history: Mapping[str, AlbumProgress]) -> None:
        """Replace last successful observations, keyed by the current account drafts."""
        if not self._runtime_active:
            for key in self._history.keys() - history.keys():
                self._snapshots.pop(key, None)
        self._history = dict(history)
        self._refresh_progress()
        self._update_explanation()

    def set_snapshot(self, snapshot: UserRunSnapshot) -> None:
        # Runtime identifiers are locked during a run, but editable afterwards.
        key = next((key for key, name in self._accounts.items() if name == snapshot.identifier), None)
        if key is None:
            return
        self._snapshots[key] = snapshot
        self._refresh_progress()
        self._update_explanation()

    def clear_snapshots(self) -> None:
        self._snapshots.clear()
        self._refresh_progress()
        self._update_explanation()

    def retranslate(self) -> None:
        self.title_label.setText(tr("album.page.title"))
        self.reload_button.setText(tr("album.page.action.reload"))
        self.save_button.setText(tr("album.page.action.save"))
        self.once_button.setText(tr("album.page.action.once"))
        self.mode_banner.label.setText(tr("album.page.mode_hint.paint"))
        self.switch_combined_button.setText(tr("album.page.mode_hint.switch_combined"))
        self.runtime_banner.label.setText(tr("album.page.runtime.hint"))
        retranslate_all(self.settings_panel, self.progress_view, self.feedback_card)
        self._update_explanation()
        self._refresh_activity()
