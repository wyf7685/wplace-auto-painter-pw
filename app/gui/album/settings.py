"""Album automation and purchase settings draft, validation and Fluent editor."""

import math
from dataclasses import dataclass
from typing import Literal, LiteralString

from pydantic import ValidationError
from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    ComboBox,
    LineEdit,
    SimpleCardWidget,
    StrongBodyLabel,
    SwitchButton,
)

from app.i18n import tr, tr_lazy
from app.wplace.album.config import AlbumConfig, Balanced, Capacity, Packs
from app.wplace.album.progress import AlbumProgress
from app.wplace.album.purchase import energy_goal, threshold

from ..config.forms.feedback import ErrorLabel, set_control_error
from ..theme import ThemeContext, bind_theme, colors, set_label_color
from .accounts import AlbumIssue

__all__ = ["AlbumSettingsDraft", "PolicyMode", "SettingsPanel", "SettingsParse", "purchase_explanation"]

type PolicyMode = Literal["none", "balanced", "capacity", "packs"]
type CapacityKind = Literal["hours", "max"]

POLICY_MODES: tuple[PolicyMode, ...] = ("none", "balanced", "capacity", "packs")
CAPACITY_KINDS: tuple[CapacityKind, ...] = ("hours", "max")

_POLICY_LABELS: tuple[LiteralString, ...] = (
    "album.page.policy.none",
    "album.page.policy.balanced",
    "album.page.policy.capacity",
    "album.page.policy.packs",
)
_CAPACITY_KIND_LABELS: tuple[LiteralString, ...] = (
    "album.page.purchase.target_kind.hours",
    "album.page.purchase.target_kind.max",
)


@dataclass(slots=True)
class _PurchaseBase:
    target_mice: str = "2"
    retain_gold: str = "0"


@dataclass(slots=True)
class _BalancedBranch(_PurchaseBase):
    target_hours: str = "3"


@dataclass(slots=True)
class _CapacityBranch(_PurchaseBase):
    target_kind: CapacityKind = "hours"
    target_hours: str = "3"
    target_max: str = "200"
    buy_packs_after_target: bool = True


@dataclass(frozen=True, slots=True)
class SettingsParse:
    config: AlbumConfig | None
    issues: tuple[AlbumIssue, ...]


def _number_text(value: float) -> str:
    return str(int(value)) if value.is_integer() else str(value)


class AlbumSettingsDraft:
    """Raw settings draft preserving inactive purchase branch inputs."""

    def __init__(self) -> None:
        self.min_energy = "50"
        self._last_valid_min_energy = 50
        self.auto_join = False
        self.open_packs = True
        self.place_stickers = True
        self.trade_duplicates = False
        self.mode: PolicyMode = "none"
        self.balanced = _BalancedBranch()
        self.capacity = _CapacityBranch()
        self.packs = _PurchaseBase()
        self.load_config(AlbumConfig())

    def load_config(self, config: AlbumConfig) -> None:
        self._last_valid_min_energy = config.min_energy
        self.min_energy = str(config.min_energy)
        self.auto_join = config.auto_join
        self.open_packs = config.open_packs
        self.place_stickers = config.place_stickers
        self.trade_duplicates = config.trade_duplicates
        self.mode = "none"
        self.balanced = _BalancedBranch()
        self.capacity = _CapacityBranch()
        self.packs = _PurchaseBase()
        policy = config.auto_purchase
        if isinstance(policy, Balanced):
            self.mode = "balanced"
            self.balanced = _BalancedBranch(
                target_mice=str(policy.target_mice),
                retain_gold=str(policy.retain_gold),
                target_hours=_number_text(policy.target_hours),
            )
        elif isinstance(policy, Capacity):
            self.mode = "capacity"
            branch = _CapacityBranch(
                target_mice=str(policy.target_mice),
                retain_gold=str(policy.retain_gold),
                buy_packs_after_target=policy.buy_packs_after_target,
            )
            if policy.target_hours is not None:
                branch.target_kind = "hours"
                branch.target_hours = _number_text(policy.target_hours)
            else:
                assert policy.target_max is not None
                branch.target_kind = "max"
                branch.target_max = str(policy.target_max)
            self.capacity = branch
        elif isinstance(policy, Packs):
            self.mode = "packs"
            self.packs = _PurchaseBase(
                target_mice=str(policy.target_mice),
                retain_gold=str(policy.retain_gold),
            )

    def raw_state(self) -> tuple[object, ...]:
        if self.mode == "none":
            policy: tuple[object, ...] = ()
        elif self.mode == "balanced":
            branch = self.balanced
            policy = (branch.target_hours, branch.target_mice, branch.retain_gold)
        elif self.mode == "capacity":
            branch = self.capacity
            target = branch.target_hours if branch.target_kind == "hours" else branch.target_max
            policy = (
                branch.target_kind,
                target,
                branch.target_mice,
                branch.retain_gold,
                branch.buy_packs_after_target,
            )
        else:
            branch = self.packs
            policy = (branch.target_mice, branch.retain_gold)
        return (
            self.mode,
            self.min_energy,
            self.auto_join,
            self.open_packs,
            self.place_stickers,
            self.trade_duplicates,
            policy,
        )

    def parse(self) -> SettingsParse:
        issues: list[AlbumIssue] = []
        if self.mode in ("none", "packs"):
            min_energy = _parse_integer(
                self.min_energy,
                issues,
                field="min_energy",
                label_key="album.page.automation.min_energy",
                minimum=1,
            )
            if min_energy is not None:
                self._last_valid_min_energy = min_energy
        else:
            # Balanced/Capacity derive the energy goal from the purchase policy; keep the raw draft
            # for switching back while persisting the last valid value for the disabled field.
            min_energy = self._last_valid_min_energy
        policy: Balanced | Capacity | Packs | None = None
        if self.mode != "none":
            target_mice, retain_gold = self._parse_purchase_base(issues)
            if self.mode == "balanced":
                hours = _parse_hours(self.balanced.target_hours, issues)
                if hours is not None and target_mice is not None and retain_gold is not None:
                    policy = Balanced(
                        type="balanced",
                        target_hours=hours,
                        target_mice=target_mice,
                        retain_gold=retain_gold,
                    )
            elif self.mode == "capacity":
                branch = self.capacity
                buy_after = branch.buy_packs_after_target
                if branch.target_kind == "hours":
                    hours = _parse_hours(branch.target_hours, issues)
                    if hours is not None and target_mice is not None and retain_gold is not None:
                        policy = Capacity(
                            type="capacity",
                            target_hours=hours,
                            target_mice=target_mice,
                            retain_gold=retain_gold,
                            buy_packs_after_target=buy_after,
                        )
                else:
                    target_max = _parse_integer(
                        branch.target_max,
                        issues,
                        field="purchase.target_max",
                        label_key="album.page.purchase.target_max",
                        minimum=100,
                    )
                    if target_max is not None and target_mice is not None and retain_gold is not None:
                        policy = Capacity(
                            type="capacity",
                            target_max=target_max,
                            target_mice=target_mice,
                            retain_gold=retain_gold,
                            buy_packs_after_target=buy_after,
                        )
            elif target_mice is not None and retain_gold is not None:
                policy = Packs(type="packs", target_mice=target_mice, retain_gold=retain_gold)
        if issues or min_energy is None:
            return SettingsParse(None, tuple(issues))
        try:
            config = AlbumConfig(
                min_energy=min_energy,
                auto_join=self.auto_join,
                open_packs=self.open_packs,
                place_stickers=self.place_stickers,
                trade_duplicates=self.trade_duplicates,
                auto_purchase=policy,
            )
        except ValidationError:
            return SettingsParse(None, (AlbumIssue("album.page.error.invalid_config"),))
        return SettingsParse(config, ())

    def _parse_purchase_base(self, issues: list[AlbumIssue]) -> tuple[int | None, int | None]:
        if self.mode == "balanced":
            branch: _PurchaseBase = self.balanced
        elif self.mode == "capacity":
            branch = self.capacity
        else:
            branch = self.packs
        target_mice = _parse_integer(
            branch.target_mice,
            issues,
            field="purchase.target_mice",
            label_key="album.page.purchase.target_mice",
            minimum=0,
        )
        retain_gold = _parse_integer(
            branch.retain_gold,
            issues,
            field="purchase.retain_gold",
            label_key="album.page.purchase.retain_gold",
            minimum=0,
        )
        return target_mice, retain_gold


def _label_params(label_key: LiteralString) -> tuple[tuple[str, object], ...]:
    return (("field", tr_lazy(label_key)),)


def _parse_integer(
    raw: str,
    issues: list[AlbumIssue],
    *,
    field: str,
    label_key: LiteralString,
    minimum: int | None = None,
) -> int | None:
    text = raw.strip()
    if not text:
        issues.append(AlbumIssue("album.page.error.integer", field=field, params=_label_params(label_key)))
        return None
    try:
        value = int(text)
    except ValueError:
        issues.append(AlbumIssue("album.page.error.integer", field=field, params=_label_params(label_key)))
        return None
    if minimum is not None and value < minimum:
        issues.append(
            AlbumIssue(
                "album.page.error.too_small",
                field=field,
                params=(*_label_params(label_key), ("minimum", minimum)),
            )
        )
        return None
    return value


def _parse_hours(raw: str, issues: list[AlbumIssue]) -> float | None:
    params = _label_params("album.page.purchase.target_hours")
    text = raw.strip()
    if not text:
        issues.append(AlbumIssue("album.page.error.number", field="purchase.target_hours", params=params))
        return None
    try:
        value = float(text)
    except ValueError:
        issues.append(AlbumIssue("album.page.error.number", field="purchase.target_hours", params=params))
        return None
    if not math.isfinite(value):
        issues.append(AlbumIssue("album.page.error.number", field="purchase.target_hours", params=params))
        return None
    if not 0 < value <= 168:
        issues.append(AlbumIssue("album.page.error.hours", field="purchase.target_hours", params=params))
        return None
    return value


def purchase_explanation(
    config: AlbumConfig,
    album: AlbumProgress | None,
    *,
    account_selected: bool,
    historical: bool,
) -> tuple[str, ...]:
    """Build the localized policy summary and current energy-goal explanation."""
    policy = config.auto_purchase
    mode: PolicyMode = "none" if policy is None else policy.type
    lines = [tr(f"album.page.policy.{mode}.summary")]
    if album is None:
        key = "album.page.explanation.waiting_snapshot" if account_selected else "album.page.explanation.select_account"
        lines.append(tr(key))
        return tuple(lines)
    if historical:
        lines.append(tr("album.page.details.history_hint"))
    goal = energy_goal(config, album)
    early = threshold(config, album, early=True)
    preferred = threshold(config, album, early=False)
    lines.append(
        tr(
            "album.page.explanation.current",
            capacity=album.capacity,
            seconds=_number_text(float(album.recharge_seconds)),
        )
    )
    if policy is None or isinstance(policy, Packs):
        lines.append(tr("album.page.explanation.goal.min_energy", energy=goal))
    elif isinstance(policy, Capacity) and policy.target_hours is None:
        lines.append(tr("album.page.explanation.goal.max", energy=goal))
    else:
        assert isinstance(policy, Balanced | Capacity)
        assert policy.target_hours is not None
        lines.append(
            tr(
                "album.page.explanation.goal.hours",
                hours=_number_text(policy.target_hours),
                energy=goal,
            )
        )
    lines.append(tr("album.page.explanation.thresholds", early=early, preferred=preferred))
    if historical:
        lines.append(tr("album.page.explanation.observed", energy=album.energy))
    elif album.energy >= preferred:
        lines.append(
            tr(
                "album.page.explanation.energy_ready_preferred",
                energy=album.energy,
                preferred=preferred,
            )
        )
    elif album.energy >= early:
        lines.append(tr("album.page.explanation.energy_ready_early", energy=album.energy, early=early))
    else:
        lines.append(tr("album.page.explanation.energy_waiting", energy=album.energy, early=early))
    if preferred < goal:
        lines.append(
            tr(
                "album.page.explanation.capacity_capped",
                capacity=album.capacity,
                goal=goal,
                capped=preferred,
            )
        )
    else:
        lines.append(tr("album.page.explanation.capacity_ok", capacity=album.capacity, goal=goal))
    return tuple(lines)


class SettingsPanel(QWidget):
    """Fluent automation and auto-purchase cards backed by one raw draft."""

    changed = Signal()

    def __init__(self, draft: AlbumSettingsDraft, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.draft = draft
        self._loading = False
        self._editable = True
        self._issues: tuple[AlbumIssue, ...] = ()
        self._translated_labels: list[tuple[QLabel, LiteralString]] = []
        self._tooltips: list[tuple[QWidget, LiteralString]] = []
        self._dividers: list[QFrame] = []
        self._build_ui()
        bind_theme(self)
        self.sync_controls()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)
        cards = QHBoxLayout()
        cards.setContentsMargins(0, 0, 0, 0)
        cards.setSpacing(12)
        cards.addWidget(self._build_automation_card(), 1, alignment=Qt.AlignmentFlag.AlignTop)
        cards.addWidget(self._build_purchase_card(), 1, alignment=Qt.AlignmentFlag.AlignTop)
        root.addLayout(cards)

    def _card(self, parent: QWidget, title_key: LiteralString) -> tuple[SimpleCardWidget, QVBoxLayout]:
        card = SimpleCardWidget(parent)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 10, 16, 12)
        layout.setSpacing(8)
        title = StrongBodyLabel(card)
        self._translated_labels.append((title, title_key))
        layout.addWidget(title)
        divider = QFrame(card)
        divider.setObjectName("albumSettingsDivider")
        divider.setFixedHeight(1)
        self._dividers.append(divider)
        layout.addWidget(divider)
        return card, layout

    def _label(self, parent: QWidget, key: LiteralString) -> BodyLabel:
        label = BodyLabel(parent)
        label.setWordWrap(True)
        label.setMinimumWidth(0)
        self._translated_labels.append((label, key))
        return label

    def _switch_row(
        self,
        parent: QWidget,
        layout: QVBoxLayout,
        key: LiteralString,
    ) -> tuple[QWidget, BodyLabel, SwitchButton]:
        row = QWidget(parent)
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(12)
        label = self._label(row, key)
        switch = SwitchButton(row)
        switch.setOnText("")
        switch.setOffText("")
        switch.label.hide()
        switch.hBox.setSpacing(0)
        row_layout.addWidget(label, 1, alignment=Qt.AlignmentFlag.AlignVCenter)
        row_layout.addWidget(switch, 0, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(row)
        return row, label, switch

    def _field_row(
        self,
        parent: QWidget,
        layout: QVBoxLayout,
        label_key: LiteralString,
        control: QWidget,
    ) -> tuple[QWidget, BodyLabel]:
        row = QWidget(parent)
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(12)
        label = self._label(row, label_key)
        control.setMinimumWidth(112)
        row_layout.addWidget(label, 3, alignment=Qt.AlignmentFlag.AlignVCenter)
        row_layout.addWidget(control, 2, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(row)
        return row, label

    def _build_automation_card(self) -> SimpleCardWidget:
        card, layout = self._card(self, "album.page.automation.title")
        _, _, self.auto_join_switch = self._switch_row(card, layout, "album.page.automation.auto_join")
        _, _, self.open_packs_switch = self._switch_row(card, layout, "album.page.automation.open_packs")
        _, _, self.place_stickers_switch = self._switch_row(card, layout, "album.page.automation.place_stickers")
        _, _, self.trade_duplicates_switch = self._switch_row(card, layout, "album.page.automation.trade_duplicates")

        self.min_energy_row = QWidget(card)
        min_layout = QVBoxLayout(self.min_energy_row)
        min_layout.setContentsMargins(0, 0, 0, 0)
        min_layout.setSpacing(4)
        line = QWidget(self.min_energy_row)
        line_layout = QHBoxLayout(line)
        line_layout.setContentsMargins(0, 0, 0, 0)
        line_layout.setSpacing(12)
        self.min_energy_label = self._label(line, "album.page.automation.min_energy")
        self.min_energy_edit = LineEdit(line)
        self.min_energy_edit.setObjectName("albumMinEnergyEdit")
        self.min_energy_edit.setMinimumWidth(112)
        line_layout.addWidget(self.min_energy_label, 3, alignment=Qt.AlignmentFlag.AlignVCenter)
        line_layout.addWidget(self.min_energy_edit, 2, alignment=Qt.AlignmentFlag.AlignVCenter)
        min_layout.addWidget(line)
        self.min_energy_hint = CaptionLabel(self.min_energy_row)
        self.min_energy_hint.setWordWrap(True)
        self.min_energy_hint.setTextFormat(Qt.TextFormat.PlainText)
        set_label_color(self.min_energy_hint, colors.TEXT_MUTED)
        min_layout.addWidget(self.min_energy_hint)
        layout.addWidget(self.min_energy_row)

        self.automation_feedback = ErrorLabel()
        self.automation_feedback.setObjectName("albumAutomationFeedback")
        set_label_color(self.automation_feedback, colors.ERROR_ACCENT)
        layout.addWidget(self.automation_feedback)

        self.auto_join_switch.checkedChanged.connect(lambda value: self._set_bool("auto_join", value))
        self.open_packs_switch.checkedChanged.connect(lambda value: self._set_bool("open_packs", value))
        self.place_stickers_switch.checkedChanged.connect(lambda value: self._set_bool("place_stickers", value))
        self.trade_duplicates_switch.checkedChanged.connect(lambda value: self._set_bool("trade_duplicates", value))
        self.min_energy_edit.textChanged.connect(self._on_text_changed)
        return card

    def _build_purchase_card(self) -> SimpleCardWidget:
        card, layout = self._card(self, "album.page.purchase.title")

        self.purchase_mode_combo = ComboBox(card)
        self.purchase_mode_combo.setObjectName("albumPurchaseModeCombo")
        for key in _POLICY_LABELS:
            self.purchase_mode_combo.addItem(tr(key))
        self.purchase_mode_row, self.purchase_mode_label = self._field_row(
            card, layout, "album.page.purchase.mode", self.purchase_mode_combo
        )

        self.capacity_kind_combo = ComboBox(card)
        self.capacity_kind_combo.setObjectName("albumCapacityKindCombo")
        for key in _CAPACITY_KIND_LABELS:
            self.capacity_kind_combo.addItem(tr(key))
        self.capacity_kind_row, _ = self._field_row(
            card, layout, "album.page.purchase.target_kind", self.capacity_kind_combo
        )

        self.target_hours_edit = LineEdit(card)
        self.target_hours_edit.setObjectName("albumTargetHoursEdit")
        self.target_hours_row, _ = self._field_row(
            card, layout, "album.page.purchase.target_hours", self.target_hours_edit
        )
        self._tooltips.append((self.target_hours_row, "album.page.purchase.target_hours.help"))

        self.target_max_edit = LineEdit(card)
        self.target_max_edit.setObjectName("albumTargetMaxEdit")
        self.target_max_row, _ = self._field_row(card, layout, "album.page.purchase.target_max", self.target_max_edit)
        self._tooltips.append((self.target_max_row, "album.page.purchase.target_max.help"))

        self.target_mice_edit = LineEdit(card)
        self.target_mice_edit.setObjectName("albumTargetMiceEdit")
        self.target_mice_row, _ = self._field_row(
            card, layout, "album.page.purchase.target_mice", self.target_mice_edit
        )
        self._tooltips.append((self.target_mice_row, "album.page.purchase.target_mice.help"))

        self.retain_gold_edit = LineEdit(card)
        self.retain_gold_edit.setObjectName("albumRetainGoldEdit")
        self.retain_gold_row, _ = self._field_row(
            card, layout, "album.page.purchase.retain_gold", self.retain_gold_edit
        )
        self._tooltips.append((self.retain_gold_row, "album.page.purchase.retain_gold.help"))

        self.buy_packs_row, _, self.buy_packs_switch = self._switch_row(
            card, layout, "album.page.purchase.buy_packs_after_target"
        )

        self.purchase_explanation_box = QFrame(card)
        self.purchase_explanation_box.setObjectName("albumExplanationBox")
        explanation_layout = QVBoxLayout(self.purchase_explanation_box)
        explanation_layout.setContentsMargins(12, 9, 12, 9)
        explanation_layout.setSpacing(0)
        self.purchase_explanation = CaptionLabel(self.purchase_explanation_box)
        self.purchase_explanation.setObjectName("albumPurchaseExplanation")
        self.purchase_explanation.setWordWrap(True)
        self.purchase_explanation.setTextFormat(Qt.TextFormat.PlainText)
        self.purchase_explanation.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        set_label_color(self.purchase_explanation, colors.TEXT_MUTED)
        explanation_layout.addWidget(self.purchase_explanation)
        layout.addWidget(self.purchase_explanation_box)

        self.purchase_feedback = ErrorLabel()
        self.purchase_feedback.setObjectName("albumPurchaseFeedback")
        set_label_color(self.purchase_feedback, colors.ERROR_ACCENT)
        layout.addWidget(self.purchase_feedback)

        self.purchase_mode_combo.currentIndexChanged.connect(self._on_purchase_mode_changed)
        self.capacity_kind_combo.currentIndexChanged.connect(self._on_capacity_kind_changed)
        self.buy_packs_switch.checkedChanged.connect(self._on_buy_packs_changed)
        for edit in (self.target_hours_edit, self.target_max_edit, self.target_mice_edit, self.retain_gold_edit):
            edit.textChanged.connect(self._on_text_changed)
        return card

    def _controls(self) -> dict[str, QWidget]:
        return {
            "min_energy": self.min_energy_edit,
            "purchase.mode": self.purchase_mode_combo,
            "purchase.target_kind": self.capacity_kind_combo,
            "purchase.target_hours": self.target_hours_edit,
            "purchase.target_max": self.target_max_edit,
            "purchase.target_mice": self.target_mice_edit,
            "purchase.retain_gold": self.retain_gold_edit,
            "purchase.buy_packs_after_target": self.buy_packs_switch,
            "auto_join": self.auto_join_switch,
            "open_packs": self.open_packs_switch,
            "place_stickers": self.place_stickers_switch,
            "trade_duplicates": self.trade_duplicates_switch,
        }

    def load_config(self, config: AlbumConfig) -> None:
        self.draft.load_config(config)
        self.sync_controls()
        self.set_issues(())

    def sync_controls(self) -> None:
        self._loading = True
        try:
            self._set_text(self.min_energy_edit, self.draft.min_energy)
            self._set_switch(self.auto_join_switch, self.draft.auto_join)
            self._set_switch(self.open_packs_switch, self.draft.open_packs)
            self._set_switch(self.place_stickers_switch, self.draft.place_stickers)
            self._set_switch(self.trade_duplicates_switch, self.draft.trade_duplicates)
            self._set_combo(self.purchase_mode_combo, POLICY_MODES.index(self.draft.mode))
            self._set_combo(self.capacity_kind_combo, CAPACITY_KINDS.index(self.draft.capacity.target_kind))
            self._set_text(self.target_hours_edit, self._target_hours_text())
            self._set_text(self.target_max_edit, self.draft.capacity.target_max)
            self._set_text(self.target_mice_edit, self._target_mice_text())
            self._set_text(self.retain_gold_edit, self._retain_gold_text())
            self._set_switch(self.buy_packs_switch, self.draft.capacity.buy_packs_after_target)
        finally:
            self._loading = False
        self._sync_dynamic_view()

    @staticmethod
    def _set_text(edit: LineEdit, text: str) -> None:
        if edit.text() != text:
            edit.setText(text)

    @staticmethod
    def _set_switch(switch: SwitchButton, checked: bool) -> None:
        if switch.isChecked() != checked:
            switch.setChecked(checked)

    @staticmethod
    def _set_combo(combo: ComboBox, index: int) -> None:
        if combo.currentIndex() != index:
            with QSignalBlocker(combo):
                combo.setCurrentIndex(index)

    def _target_hours_text(self) -> str:
        if self.draft.mode == "balanced":
            return self.draft.balanced.target_hours
        return self.draft.capacity.target_hours

    def _target_mice_text(self) -> str:
        if self.draft.mode == "balanced":
            return self.draft.balanced.target_mice
        if self.draft.mode == "capacity":
            return self.draft.capacity.target_mice
        return self.draft.packs.target_mice

    def _retain_gold_text(self) -> str:
        if self.draft.mode == "balanced":
            return self.draft.balanced.retain_gold
        if self.draft.mode == "capacity":
            return self.draft.capacity.retain_gold
        return self.draft.packs.retain_gold

    def _sync_dynamic_view(self) -> None:
        mode = self.draft.mode
        capacity = mode == "capacity"
        hours = mode == "balanced" or (capacity and self.draft.capacity.target_kind == "hours")
        target_max = capacity and self.draft.capacity.target_kind == "max"
        purchase = mode != "none"

        self.capacity_kind_row.setVisible(capacity)
        self.target_hours_row.setVisible(hours)
        self.target_max_row.setVisible(target_max)
        self.target_mice_row.setVisible(purchase)
        self.retain_gold_row.setVisible(purchase)
        self.buy_packs_row.setVisible(capacity)

        uses_min_energy = mode in ("none", "packs")
        self.min_energy_edit.setEnabled(self._editable and uses_min_energy)
        hint_key: LiteralString = (
            "album.page.automation.min_energy.hint"
            if uses_min_energy
            else "album.page.automation.min_energy.overridden"
        )
        self.min_energy_hint.setText(tr(hint_key))

        for control in (
            self.auto_join_switch,
            self.open_packs_switch,
            self.place_stickers_switch,
            self.trade_duplicates_switch,
            self.purchase_mode_combo,
        ):
            control.setEnabled(self._editable)
        self.capacity_kind_combo.setEnabled(self._editable and capacity)
        self.target_hours_edit.setEnabled(self._editable and hours)
        self.target_max_edit.setEnabled(self._editable and target_max)
        self.target_mice_edit.setEnabled(self._editable and purchase)
        self.retain_gold_edit.setEnabled(self._editable and purchase)
        self.buy_packs_switch.setEnabled(self._editable and capacity)

    def set_editable(self, editable: bool) -> None:
        if self._editable == editable:
            return
        self._editable = editable
        self._sync_dynamic_view()

    def set_issues(self, issues: tuple[AlbumIssue, ...]) -> None:
        self._issues = tuple(issues)
        self._render_issues()

    def _render_issues(self) -> None:
        invalid_fields = {issue.field for issue in self._issues if issue.field}
        for field, control in self._controls().items():
            set_control_error(control, field in invalid_fields)
        automation_issues: list[AlbumIssue] = []
        purchase_issues: list[AlbumIssue] = []
        for issue in self._issues:
            if issue.field == "min_energy":
                automation_issues.append(issue)
            else:
                purchase_issues.append(issue)
        self._set_feedback(self.automation_feedback, automation_issues)
        self._set_feedback(self.purchase_feedback, purchase_issues)

    @staticmethod
    def _set_feedback(label: ErrorLabel, issues: list[AlbumIssue]) -> None:
        if issues:
            label.setText("\n".join(issue.message() for issue in issues))
            label.show()
        else:
            label.clear()
            label.hide()

    def set_explanation(self, text: str) -> None:
        self.purchase_explanation.setText(text)
        visible = bool(text)
        self.purchase_explanation.setVisible(visible)
        self.purchase_explanation_box.setVisible(visible)

    def _set_bool(self, field: str, checked: bool) -> None:
        if self._loading:
            return
        if not self._editable:
            self.sync_controls()
            return
        setattr(self.draft, field, bool(checked))
        self.changed.emit()

    def _on_text_changed(self, text: str) -> None:
        if self._loading:
            return
        if not self._editable:
            self.sync_controls()
            return
        sender = self.sender()
        field = next((name for name, control in self._controls().items() if control is sender), None)
        if field is None:
            return
        self._set_text_field(field, text)
        self.changed.emit()

    def _set_text_field(self, field: str, text: str) -> None:
        draft = self.draft
        if field == "min_energy":
            draft.min_energy = text
        elif field == "purchase.target_hours":
            if draft.mode == "balanced":
                draft.balanced.target_hours = text
            elif draft.mode == "capacity":
                draft.capacity.target_hours = text
        elif field == "purchase.target_max":
            draft.capacity.target_max = text
        elif field == "purchase.target_mice":
            if draft.mode == "balanced":
                draft.balanced.target_mice = text
            elif draft.mode == "capacity":
                draft.capacity.target_mice = text
            elif draft.mode == "packs":
                draft.packs.target_mice = text
        elif field == "purchase.retain_gold":
            if draft.mode == "balanced":
                draft.balanced.retain_gold = text
            elif draft.mode == "capacity":
                draft.capacity.retain_gold = text
            elif draft.mode == "packs":
                draft.packs.retain_gold = text

    def _on_purchase_mode_changed(self, index: int) -> None:
        if self._loading:
            return
        if not self._editable:
            self.sync_controls()
            return
        if not 0 <= index < len(POLICY_MODES):
            return
        mode = POLICY_MODES[index]
        if mode == self.draft.mode:
            return
        self.draft.mode = mode
        self._loading = True
        try:
            self._set_text(self.target_hours_edit, self._target_hours_text())
            self._set_text(self.target_mice_edit, self._target_mice_text())
            self._set_text(self.retain_gold_edit, self._retain_gold_text())
        finally:
            self._loading = False
        self._sync_dynamic_view()
        self.changed.emit()

    def _on_capacity_kind_changed(self, index: int) -> None:
        if self._loading:
            return
        if not self._editable:
            self.sync_controls()
            return
        if not 0 <= index < len(CAPACITY_KINDS):
            return
        kind = CAPACITY_KINDS[index]
        if kind == self.draft.capacity.target_kind:
            return
        self.draft.capacity.target_kind = kind
        self._sync_dynamic_view()
        self.changed.emit()

    def _on_buy_packs_changed(self, checked: bool) -> None:
        if self._loading:
            return
        if not self._editable:
            self.sync_controls()
            return
        if self.draft.capacity.buy_packs_after_target == bool(checked):
            return
        self.draft.capacity.buy_packs_after_target = bool(checked)
        self.changed.emit()

    def retranslate(self) -> None:
        for label, key in self._translated_labels:
            label.setText(tr(key))
        for widget, key in self._tooltips:
            widget.setToolTip(tr(key))
        with QSignalBlocker(self.purchase_mode_combo):
            for index, key in enumerate(_POLICY_LABELS):
                self.purchase_mode_combo.setItemText(index, tr(key))
        with QSignalBlocker(self.capacity_kind_combo):
            for index, key in enumerate(_CAPACITY_KIND_LABELS):
                self.capacity_kind_combo.setItemText(index, tr(key))
        self._sync_dynamic_view()
        self._render_issues()

    def _apply_theme(self, theme: ThemeContext) -> None:
        line = theme.color(colors.DIVIDER_SUBTLE)
        for divider in self._dividers:
            divider.setStyleSheet(f"QFrame#albumSettingsDivider {{ background-color: {line}; border: none; }}")
        box_bg = theme.color(colors.SURFACE_SUBTLE)
        box_border = theme.color(colors.BORDER_SUBTLE)
        self.purchase_explanation_box.setStyleSheet(
            f"QFrame#albumExplanationBox {{ background-color: {box_bg}; border: 1px solid {box_border}; "
            "border-radius: 6px; }"
        )
