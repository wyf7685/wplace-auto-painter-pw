import os
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import LiteralString

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication
from qfluentwidgets import BodyLabel

from app.gui.album import AlbumPage
from app.gui.album.progress import (
    album_schedule,
    format_duration,
    format_observed,
    paint_schedule,
    render_album_schedule,
    render_paint_schedule,
)
from app.gui.runtime import RunMode
from app.i18n import lang, tr
from app.wplace.album import AlbumConfig
from app.wplace.album import model as album_model
from app.wplace.album.config import Balanced, Capacity, Packs
from app.wplace.album.progress import AlbumProgress, AlbumStatus, RunPhase, UserRunSnapshot
from app.wplace.album.task import AlbumWindow


@pytest.fixture
def qt_app() -> Iterator[QApplication]:
    instance = QApplication.instance() or QApplication([])
    assert isinstance(instance, QApplication)
    yield instance
    instance.processEvents()


@pytest.fixture
def page(qt_app: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[AlbumPage]:
    now = datetime.now(UTC)
    monkeypatch.setattr(album_model, "START", now - timedelta(days=1))
    monkeypatch.setattr(album_model, "END", now + timedelta(days=1))
    previous = lang.get_language()
    lang.set_language("en_US")
    widget = AlbumPage()
    widget.resize(900, 620)
    widget.show()
    qt_app.processEvents()
    try:
        yield widget
    finally:
        widget._timer.stop()
        widget.close()
        widget.deleteLater()
        qt_app.processEvents()
        lang.set_language(previous)


@pytest.fixture
def english() -> Iterator[None]:
    previous = lang.get_language()
    lang.set_language("en_US")
    try:
        yield
    finally:
        lang.set_language(previous)


def make_album(**overrides: object) -> AlbumProgress:
    values: dict[str, object] = {
        "energy": 95,
        "capacity": 235,
        "gold": 186,
        "packs": 2,
        "placed": 42,
        "copies": 1,
        "mice": 2,
        "clicks": 120,
        "bar": 3,
        "upgrades": ("tools", "cell", "cell", "luck"),
        "recharge_seconds": 60.0,
        "observed_at": datetime(2026, 12, 26, 12, 0, tzinfo=UTC),
        "holds": 2,
        "taps": 30,
        "opened": 4,
        "pasted": 3,
        "trades": 1,
        "spent": 250,
        "rarity": (20, 12, 7, 3),
    }
    values.update(overrides)
    return AlbumProgress.model_validate(values)


def make_snapshot(
    identifier: str = "alice",
    *,
    phase: RunPhase = RunPhase.WAITING,
    album: AlbumProgress | None = None,
    album_status: AlbumStatus | None = None,
    album_window: AlbumWindow | None = None,
    paint_at: float | None = None,
    paint_retry: bool = False,
    isolated_album_failure: bool = False,
) -> UserRunSnapshot:
    if album_status is None:
        album_status = AlbumStatus.ACTIVE if album is not None else AlbumStatus.PENDING
    return UserRunSnapshot(
        identifier=identifier,
        phase=phase,
        album=album,
        album_status=album_status,
        album_window=album_window,
        paint_at=paint_at,
        paint_retry=paint_retry,
        isolated_album_failure=isolated_album_failure,
    )


def stat_text(page: AlbumPage, name: str) -> str:
    label = page.findChild(BodyLabel, f"albumStat.{name}")
    assert isinstance(label, BodyLabel)
    return label.text()


def test_load_config_round_trips_all_purchase_modes_and_tracks_dirty(page: AlbumPage) -> None:
    changes: list[None] = []
    page.changed.connect(lambda: changes.append(None))
    page.set_accounts({"user-1": "alice", "user-2": "bob"})
    configs = [
        AlbumConfig(),
        AlbumConfig(min_energy=70, auto_join=True, open_packs=False, place_stickers=False, trade_duplicates=True),
        AlbumConfig(users=["bob"], auto_purchase=Balanced(type="balanced", target_hours=3.0)),
        AlbumConfig(
            users=["alice"],
            auto_purchase=Balanced(type="balanced", target_hours=4.5, target_mice=3, retain_gold=10),
        ),
        AlbumConfig(
            users=["alice"],
            auto_purchase=Capacity(
                type="capacity",
                target_hours=6.0,
                target_mice=1,
                retain_gold=5,
                buy_packs_after_target=False,
            ),
        ),
        AlbumConfig(
            users=["alice"],
            auto_purchase=Capacity(
                type="capacity",
                target_max=120,
                target_mice=2,
                retain_gold=15,
                buy_packs_after_target=True,
            ),
        ),
        AlbumConfig(users=["bob"], auto_purchase=Packs(type="packs", target_mice=4, retain_gold=20)),
    ]
    for config in configs:
        page.load_config(config)
        assert page.config() == config
        assert not page.is_dirty()
        assert page.settings_panel.min_energy_edit.text() == str(config.min_energy)
    assert not changes

    page.load_config(AlbumConfig())
    page.settings_panel.open_packs_switch.setChecked(False)
    assert page.is_dirty()
    assert len(changes) == 1
    assert not page.config().open_packs
    page.mark_saved()
    assert not page.is_dirty()
    page.load_config(AlbumConfig())
    page.settings_panel.open_packs_switch.setChecked(False)
    page.settings_panel.open_packs_switch.setChecked(True)
    assert not page.is_dirty()
    assert len(changes) == 3


def test_all_vs_specified_accounts_and_renamed_keys(page: AlbumPage) -> None:
    page.set_accounts({"user-1": "alice", "user-2": "bob"})
    page.load_config(AlbumConfig(users=["alice"]))
    assert page.config().users == ["alice"]
    rows = page.progress_view.rows
    assert rows["user-1"].checkbox.isChecked()
    assert not rows["user-2"].checkbox.isChecked()
    assert not page.progress_view.all_checkbox.isChecked()
    assert rows["user-1"].checkbox.isEnabled()

    rows["user-2"].checkbox.click()
    assert page.config().users == ["alice", "bob"]
    assert not page.progress_view.all_checkbox.isChecked()
    page.mark_saved()
    assert not page.is_dirty()

    page.progress_view.all_checkbox.click()
    assert page.progress_view.all_checkbox.isChecked()
    assert page.config().users is None
    assert page.is_dirty()
    assert not rows["user-1"].checkbox.isEnabled()
    assert rows["user-2"].checkbox.isChecked()
    page.progress_view.all_checkbox.click()
    assert page.config().users == ["alice", "bob"]
    assert rows["user-1"].checkbox.isEnabled()
    assert not page.progress_view.all_checkbox.isChecked()

    page.mark_saved()
    page.set_accounts({"user-1": "alice-renamed", "user-2": "bob-renamed"})
    assert page.config().users == ["alice-renamed", "bob-renamed"]
    assert page.is_dirty()
    assert rows["user-1"].checkbox.isChecked()

    page.mark_saved()
    page.set_accounts({"user-1": "alice-renamed"})
    assert len(page.progress_view.unresolved_rows) == 1
    assert "bob-renamed" in page.progress_view.unresolved_rows[0].label.text()
    with pytest.raises(ValueError, match="bob-renamed"):
        page.config()
    assert page.progress_view.accounts_feedback.isHidden()
    assert not page.progress_view.all_checkbox.isChecked()

    page.progress_view.unresolved_rows[0].button.click()
    assert not page.progress_view.unresolved_rows
    assert page.config().users == ["alice-renamed"]


def test_load_order_resolves_saved_references_without_dirtying(page: AlbumPage) -> None:
    page.load_config(AlbumConfig(users=["ghost", "alice"]))
    with pytest.raises(ValueError, match="ghost"):
        page.config()
    assert not page.is_dirty()
    page.set_accounts({"key-a": "alice", "key-b": "bob"})
    with pytest.raises(ValueError, match="ghost"):
        page.config()
    page.progress_view.unresolved_rows[0].button.click()
    assert page.config().users == ["alice"]
    page.mark_saved()

    page.set_accounts({})
    page.load_config(AlbumConfig(users=["alice", "bob"]))
    assert not page.is_dirty()
    with pytest.raises(ValueError, match="alice"):
        page.config()
    page.set_accounts({"key-a": "alice", "key-b": "bob"})
    assert page.config().users == ["alice", "bob"]
    assert not page.is_dirty()


def test_rebind_accounts_maps_identifiers_and_keeps_invalid_and_other_drafts(page: AlbumPage) -> None:
    page.set_accounts({"old-1": "a", "old-2": "b", "old-3": "c"})
    page.load_config(AlbumConfig(users=["a", "ghost"]))
    page.progress_view.rows["old-2"].checkbox.click()
    page.progress_view.rows["old-1"].clicked.emit("old-1")
    page.settings_panel.trade_duplicates_switch.setChecked(True)
    page.settings_panel.purchase_mode_combo.setCurrentIndex(2)
    page.settings_panel.capacity_kind_combo.setCurrentIndex(1)
    page.settings_panel.target_max_edit.setText("130")
    assert page.progress_view._selected_key == "old-1"

    page.rebind_accounts({"new-1": "a", "new-2": "b", "new-3": "c"})
    assert list(page.progress_view.rows) == ["new-1", "new-2", "new-3"]
    assert page.progress_view._selected_key == "new-1"
    assert page.progress_view.rows["new-1"].checkbox.isChecked()
    assert page.progress_view.rows["new-2"].checkbox.isChecked()
    assert not page.progress_view.rows["new-3"].checkbox.isChecked()
    assert len(page.progress_view.unresolved_rows) == 1
    assert "ghost" in page.progress_view.unresolved_rows[0].label.text()
    with pytest.raises(ValueError, match="ghost"):
        page.config()
    page.progress_view.unresolved_rows[0].button.click()
    config = page.config()
    assert config.users == ["a", "b"]
    assert config.trade_duplicates is True
    assert isinstance(config.auto_purchase, Capacity)
    assert config.auto_purchase.target_max == 130

    page.rebind_accounts({"new-1": "a", "new-3": "c"})
    with pytest.raises(ValueError, match="b"):
        page.config()
    assert "b" in page.progress_view.unresolved_rows[0].label.text()
    page.rebind_accounts({"new-2": "b", "new-1": "a"})
    assert page.config().users == ["a", "b"]
    assert not page.progress_view.unresolved_rows


def test_invalid_min_energy_is_retained_but_does_not_block_other_policies(page: AlbumPage) -> None:
    page.set_accounts({"u1": "alice"})
    page.load_config(AlbumConfig(users=["alice"], min_energy=60))
    panel = page.settings_panel
    panel.min_energy_edit.setText("65")
    assert page.config().min_energy == 65
    panel.min_energy_edit.setText("0")
    with pytest.raises(ValueError, match="at least 1"):
        page.config()
    assert not panel.automation_feedback.isHidden()
    assert panel.purchase_feedback.isHidden()
    assert panel.min_energy_edit.isError()

    panel.purchase_mode_combo.setCurrentIndex(1)
    assert not panel.min_energy_edit.isEnabled()
    assert panel.min_energy_edit.text() == "0"
    assert panel.automation_feedback.isHidden()
    assert panel.purchase_feedback.isHidden()
    assert not panel.min_energy_edit.isError()
    assert page.config().min_energy == 65
    page.mark_saved()
    assert not page.is_dirty()

    panel.purchase_mode_combo.setCurrentIndex(0)
    assert panel.min_energy_edit.isEnabled()
    assert panel.min_energy_edit.text() == "0"
    expected = tr("album.page.error.too_small", field=tr("album.page.automation.min_energy"), minimum=1)
    with pytest.raises(ValueError, match=re.escape(expected)):
        page.config()
    panel.min_energy_edit.setText("70")
    assert page.config().min_energy == 70

    panel.purchase_mode_combo.setCurrentIndex(2)
    panel.min_energy_edit.setText("bad")
    assert page.config().min_energy == 70


def test_purchase_modes_keep_branch_drafts_and_dynamic_fields(page: AlbumPage) -> None:
    page.set_accounts({"u1": "alice"})
    page.load_config(AlbumConfig(users=["alice"]))
    panel = page.settings_panel
    panel.min_energy_edit.setText("65")
    panel.auto_join_switch.setChecked(True)
    panel.open_packs_switch.setChecked(False)
    panel.place_stickers_switch.setChecked(False)
    panel.trade_duplicates_switch.setChecked(True)
    config = page.config()
    assert config.min_energy == 65
    assert config.auto_join is True
    assert config.open_packs is False
    assert config.place_stickers is False
    assert config.trade_duplicates is True
    assert config.auto_purchase is None
    assert panel.min_energy_edit.isEnabled()

    panel.purchase_mode_combo.setCurrentIndex(1)
    assert not panel.min_energy_edit.isEnabled()
    assert panel.min_energy_hint.text() == tr("album.page.automation.min_energy.overridden")
    assert not panel.target_hours_row.isHidden()
    assert panel.target_max_row.isHidden()
    assert panel.capacity_kind_row.isHidden()
    assert panel.buy_packs_row.isHidden()
    assert not panel.target_mice_row.isHidden()
    assert not panel.retain_gold_row.isHidden()
    panel.target_hours_edit.setText("4.5")
    panel.target_mice_edit.setText("3")
    panel.retain_gold_edit.setText("10")
    assert page.config().auto_purchase == Balanced(type="balanced", target_hours=4.5, target_mice=3, retain_gold=10)

    panel.purchase_mode_combo.setCurrentIndex(2)
    assert not panel.min_energy_edit.isEnabled()
    assert not panel.capacity_kind_row.isHidden()
    assert not panel.target_hours_row.isHidden()
    assert panel.target_max_row.isHidden()
    panel.capacity_kind_combo.setCurrentIndex(1)
    assert panel.target_hours_row.isHidden()
    assert not panel.target_max_row.isHidden()
    panel.target_max_edit.setText("123")
    panel.target_mice_edit.setText("4")
    panel.retain_gold_edit.setText("5")
    panel.buy_packs_switch.setChecked(False)
    assert page.config().auto_purchase == Capacity(
        type="capacity",
        target_max=123,
        target_mice=4,
        retain_gold=5,
        buy_packs_after_target=False,
    )

    panel.purchase_mode_combo.setCurrentIndex(3)
    assert panel.min_energy_edit.isEnabled()
    assert not panel.target_mice_row.isHidden()
    assert panel.target_max_row.isHidden()
    panel.target_mice_edit.setText("1")
    panel.retain_gold_edit.setText("2")
    assert page.config().auto_purchase == Packs(type="packs", target_mice=1, retain_gold=2)

    panel.purchase_mode_combo.setCurrentIndex(1)
    assert panel.target_hours_edit.text() == "4.5"
    assert panel.target_mice_edit.text() == "3"
    assert panel.retain_gold_edit.text() == "10"
    assert page.config().auto_purchase == Balanced(type="balanced", target_hours=4.5, target_mice=3, retain_gold=10)

    panel.purchase_mode_combo.setCurrentIndex(2)
    assert panel.capacity_kind_combo.currentIndex() == 1
    assert panel.target_max_edit.text() == "123"
    assert panel.target_mice_edit.text() == "4"
    assert panel.retain_gold_edit.text() == "5"
    assert not panel.buy_packs_switch.isChecked()
    assert page.config().auto_purchase == Capacity(
        type="capacity",
        target_max=123,
        target_mice=4,
        retain_gold=5,
        buy_packs_after_target=False,
    )


@pytest.mark.parametrize(
    ("setter", "label_key", "value", "message_key", "minimum"),
    [
        ("min_energy_edit", "album.page.automation.min_energy", "0", "album.page.error.too_small", 1),
        ("min_energy_edit", "album.page.automation.min_energy", "abc", "album.page.error.integer", None),
        ("target_hours_edit", "album.page.purchase.target_hours", "nan", "album.page.error.number", None),
        ("target_hours_edit", "album.page.purchase.target_hours", "169", "album.page.error.hours", None),
        ("target_max_edit", "album.page.purchase.target_max", "99", "album.page.error.too_small", 100),
        ("target_mice_edit", "album.page.purchase.target_mice", "-1", "album.page.error.too_small", 0),
        ("retain_gold_edit", "album.page.purchase.retain_gold", "-2", "album.page.error.too_small", 0),
    ],
)
def test_invalid_settings_raise_value_error_and_render_inline_feedback(
    page: AlbumPage,
    setter: str,
    label_key: LiteralString,
    value: str,
    message_key: LiteralString,
    minimum: int | None,
) -> None:
    if setter == "target_hours_edit":
        config = AlbumConfig(users=["alice"], auto_purchase=Balanced(type="balanced", target_hours=3.0))
    elif setter in {"target_max_edit", "target_mice_edit", "retain_gold_edit"}:
        config = AlbumConfig(users=["alice"], auto_purchase=Capacity(type="capacity", target_max=120))
    else:
        config = AlbumConfig(users=["alice"])
    page.set_accounts({"u1": "alice"})
    page.load_config(config)
    control = getattr(page.settings_panel, setter)
    control.setText(value)

    def expected() -> str:
        params: dict[str, object] = {"field": tr(label_key)}
        if minimum is not None:
            params["minimum"] = minimum
        return tr(message_key, **params)

    feedback = (
        page.settings_panel.automation_feedback
        if setter == "min_energy_edit"
        else page.settings_panel.purchase_feedback
    )
    other_feedback = (
        page.settings_panel.purchase_feedback
        if setter == "min_energy_edit"
        else page.settings_panel.automation_feedback
    )
    expected_en = expected()
    with pytest.raises(ValueError, match=re.escape(expected_en)) as exc_info:
        page.config()
    assert str(exc_info.value) == expected_en
    assert not feedback.isHidden()
    assert other_feedback.isHidden()
    assert feedback.text() == expected_en
    assert control.isError()

    previous = lang.get_language()
    lang.set_language("zh_CN")
    page.retranslate()
    try:
        assert control.text() == value
        assert feedback.text() == expected()
        assert control.isError()
    finally:
        lang.set_language(previous)
        page.retranslate()

    control.setText("3" if setter == "target_hours_edit" else "120" if setter == "target_max_edit" else "1")
    assert feedback.isHidden()
    assert other_feedback.isHidden()
    assert not control.isError()
    assert page.config() is not None


def test_account_validation_feedback_retranslates_without_losing_drafts(page: AlbumPage) -> None:
    page.set_accounts({"u1": "alice"})
    page.load_config(AlbumConfig(users=["missing"]))
    page.settings_panel.trade_duplicates_switch.setChecked(True)
    with pytest.raises(ValueError, match="missing"):
        page.config()
    assert len(page.progress_view.unresolved_rows) == 1
    assert page.progress_view.unresolved_rows[0].label.text() == tr("album.page.accounts.missing", identifier="missing")
    assert page.progress_view.accounts_feedback.isHidden()
    assert page.settings_panel.trade_duplicates_switch.isChecked()

    lang.set_language("zh_CN")
    page.retranslate()
    assert page.progress_view.unresolved_rows[0].label.text() == tr("album.page.accounts.missing", identifier="missing")
    assert page.progress_view.accounts_feedback.isHidden()
    assert page.settings_panel.trade_duplicates_switch.isChecked()
    assert page.title_label.text() == tr("album.page.title")
    assert page.once_button.text() == tr("album.page.action.once")

    page.progress_view.unresolved_rows[0].button.click()
    assert not page.progress_view.unresolved_rows
    assert page.progress_view.accounts_feedback.text() == tr("album.page.error.no_accounts")
    assert page.settings_panel.trade_duplicates_switch.isChecked()
    page.progress_view.rows["u1"].checkbox.click()
    assert page.progress_view.accounts_feedback.isHidden()
    assert page.config().users == ["alice"]
    assert page.settings_panel.trade_duplicates_switch.isChecked()
    lang.set_language("en_US")
    page.retranslate()
    assert page.title_label.text() == "Christmas Album"


def test_duplicate_account_reference_is_reported(page: AlbumPage) -> None:
    page.set_accounts({"u1": "alice", "u2": "alice"})
    page.load_config(AlbumConfig(users=["alice"]))
    assert page.config().users == ["alice"]
    page.progress_view.rows["u2"].checkbox.click()
    with pytest.raises(ValueError, match="alice"):
        page.config()
    assert not page.progress_view.accounts_feedback.isHidden()
    assert page.progress_view.accounts_feedback.text() == tr("album.page.error.duplicate_account", identifier="alice")


def test_buttons_busy_runtime_load_failed_and_activity_end(page: AlbumPage, monkeypatch: pytest.MonkeyPatch) -> None:
    page.set_accounts({"u1": "alice"})
    page.load_config(AlbumConfig(users=["missing"]))
    events: list[str] = []
    page.reload_requested.connect(lambda: events.append("reload"))
    page.save_requested.connect(lambda: events.append("save"))
    page.once_requested.connect(lambda: events.append("once"))
    page.reload_button.click()
    page.save_button.click()
    page.once_button.click()
    assert events == ["reload", "save", "once"]

    page.set_busy(True)
    assert not page.save_button.isEnabled()
    assert not page.reload_button.isEnabled()
    assert not page.once_button.isEnabled()
    assert not page.settings_panel.purchase_mode_combo.isEnabled()
    assert not page.settings_panel.open_packs_switch.isEnabled()
    assert not page.progress_view.all_checkbox.isEnabled()
    assert not page.progress_view.unresolved_rows[0].button.isEnabled()
    page.save_button.click()
    page.reload_button.click()
    page.once_button.click()
    assert events == ["reload", "save", "once"]
    page.set_busy(False)
    assert page.save_button.isEnabled()
    assert page.reload_button.isEnabled()
    assert page.once_button.isEnabled()
    assert page.settings_panel.open_packs_switch.isEnabled()
    assert page.progress_view.unresolved_rows[0].button.isEnabled()

    page.set_runtime_active(True)
    assert not page.runtime_banner.isHidden()
    assert not page.once_button.isEnabled()
    assert not page.progress_view.all_checkbox.isEnabled()
    assert not page.progress_view.unresolved_rows[0].button.isEnabled()
    assert page.save_button.isEnabled()
    assert page.reload_button.isEnabled()
    assert page.settings_panel.purchase_mode_combo.isEnabled()
    page.settings_panel.trade_duplicates_switch.setChecked(True)
    assert page.settings_panel.trade_duplicates_switch.isChecked()
    assert page.is_dirty()
    page.set_runtime_active(False)

    page.set_load_failed(True)
    page.set_error("cannot read")
    assert not page.error_banner.isHidden()
    assert page.error_label.text() == "cannot read"
    assert not page.save_button.isEnabled()
    assert not page.once_button.isEnabled()
    assert page.reload_button.isEnabled()
    assert not page.settings_panel.purchase_mode_combo.isEnabled()
    assert not page.progress_view.all_checkbox.isEnabled()
    assert not page.progress_view.unresolved_rows[0].button.isEnabled()
    events.clear()
    page.reload_button.click()
    assert events == ["reload"]
    page.set_load_failed(False)
    assert page.save_button.isEnabled()
    assert not page.error_banner.isHidden()
    page.set_error("")
    assert page.error_banner.isHidden()

    now = datetime.now(UTC)
    monkeypatch.setattr(album_model, "START", now - timedelta(days=2))
    monkeypatch.setattr(album_model, "END", now - timedelta(seconds=1))
    page._tick()
    assert not page.once_button.isEnabled()
    assert page.activity_label.text() == tr(
        "album.page.activity.ended", end=album_model.END.astimezone().strftime("%Y-%m-%d %H:%M")
    )
    events.clear()
    page.once_button.click()
    assert events == []

    monkeypatch.setattr(album_model, "START", now + timedelta(days=2))
    monkeypatch.setattr(album_model, "END", now + timedelta(days=3))
    page._tick()
    assert not page.once_button.isEnabled()
    assert page.mode_banner.isHidden()
    assert "Starts " in page.activity_label.text()


def test_mode_hint_banner_tracks_mode_runtime_busy_and_retranslate(page: AlbumPage) -> None:
    requests: list[None] = []
    page.combined_mode_requested.connect(lambda: requests.append(None))
    assert not page.mode_banner.isHidden()
    assert page.switch_combined_button.isEnabled()

    page.switch_combined_button.click()
    assert len(requests) == 1

    page.set_busy(True)
    assert not page.switch_combined_button.isEnabled()
    page.switch_combined_button.click()
    assert len(requests) == 1
    page.set_busy(False)

    page.set_runtime_active(True)
    assert page.mode_banner.isHidden()
    page.set_runtime_active(False)
    assert not page.mode_banner.isHidden()

    page.set_run_mode(RunMode.COMBINED)
    assert page.mode_banner.isHidden()
    page.set_run_mode(RunMode.PAINT)
    assert not page.mode_banner.isHidden()

    lang.set_language("zh_CN")
    page.retranslate()
    assert page.mode_banner.label.text() == tr("album.page.mode_hint.paint")
    assert page.switch_combined_button.text() == tr("album.page.mode_hint.switch_combined")


def test_progress_rows_details_rarity_totals_and_stale(page: AlbumPage) -> None:
    page.set_accounts({"u1": "alice", "u2": "bob"})
    page.load_config(AlbumConfig())
    page.set_runtime_active(True)
    now = time.monotonic()
    album = make_album()
    window = AlbumWindow(eligible_at=now + 120, preferred_at=now + 180, latest_at=now + 240)
    alice = make_snapshot(
        "alice",
        phase=RunPhase.WAITING,
        paint_at=now + 135,
        album_window=window,
        album=album,
        album_status=AlbumStatus.ACTIVE,
    )
    bob = make_snapshot("bob", phase=RunPhase.PAINTING)
    page.set_snapshot(alice)
    page.set_snapshot(bob)
    rows = page.progress_view.rows
    assert rows["u1"].account_label.text() == "alice"
    assert rows["u1"].task_label.text() == tr("album.page.phase.waiting")
    assert rows["u1"].energy_label.text() == "95 / 235"
    assert rows["u1"].gold_label.text() == "186"
    assert rows["u1"].stickers_label.text() == "42 / 50"
    assert rows["u1"].paint_label.text() == "02:15"
    assert rows["u1"].album_label.text() == "02:15 · can run early"
    assert rows["u2"].task_label.text() == tr("album.page.phase.painting")
    assert rows["u2"].paint_label.text() == "Now"

    details = page.progress_view.details
    assert details.name_label.text() == "alice"
    assert details.phase_pill.label.text() == tr("album.page.phase.waiting")
    assert details.album_pill.label.text() == tr("album.page.album_status.active")
    assert stat_text(page, "energy") == "95 / 235"
    assert stat_text(page, "gold") == "186"
    assert stat_text(page, "packs") == "2"
    assert stat_text(page, "bar") == "3"
    assert stat_text(page, "stickers") == "42 / 50"
    assert stat_text(page, "copies") == "1"
    assert stat_text(page, "mice") == "2"
    assert stat_text(page, "clicks") == "120"
    assert stat_text(page, "rarity.common") == "20 / 20"
    assert stat_text(page, "rarity.rare") == "12 / 15"
    assert stat_text(page, "rarity.epic") == "7 / 10"
    assert stat_text(page, "rarity.legendary") == "3 / 5"
    assert stat_text(page, "upgrades") == "Tools, Capacity cell ×2, Luck"
    assert stat_text(page, "last.holds") == "2"
    assert stat_text(page, "last.taps") == "30"
    assert stat_text(page, "last.opened") == "4"
    assert stat_text(page, "last.pasted") == "3"
    assert stat_text(page, "last.trades") == "1"
    assert stat_text(page, "last.spent") == "250"
    assert stat_text(page, "next_paint") == "02:15"
    assert stat_text(page, "next_album") == "02:15 · can run early"
    assert details.updated_label.text() == tr("album.page.details.updated", time=format_observed(album.observed_at))
    assert details.stale_pill.isHidden()

    rows["u2"].clicked.emit("u2")
    assert details.name_label.text() == "bob"
    assert details.phase_pill.label.text() == tr("album.page.phase.painting")
    assert stat_text(page, "energy") == tr("album.page.value.none")
    assert details.note_label.text() == tr("album.page.details.no_album")

    rows["u1"].clicked.emit("u1")
    page.set_runtime_active(False)
    assert rows["u1"].task_label.text() == tr("album.page.task.stale", phase=tr("album.page.phase.waiting"))
    assert not details.stale_pill.isHidden()
    assert details.stale_pill.label.text() == tr("album.page.details.stale")
    assert details.note_label.text() == tr("album.page.details.stale_hint")
    assert stat_text(page, "energy") == "95 / 235"

    previous = lang.get_language()
    lang.set_language("zh_CN")
    page.retranslate()
    try:
        assert details.name_label.text() == "alice"
        assert details.stale_pill.label.text() == tr("album.page.details.stale")
        assert stat_text(page, "energy") == "95 / 235"
        assert rows["u1"].energy_label.text() == "95 / 235"
        assert stat_text(page, "upgrades") == ", ".join(
            (
                tr("album.page.upgrade.tools"),
                tr("album.page.details.upgrade_item", name=tr("album.page.upgrade.cell"), count=2),
                tr("album.page.upgrade.luck"),
            )
        )
    finally:
        lang.set_language(previous)
        page.retranslate()

    page.clear_snapshots()
    assert rows["u1"].task_label.text() == tr("album.page.task.pending")
    assert rows["u1"].energy_label.text() == tr("album.page.value.none")
    assert not details.placeholder.isHidden()
    assert details.placeholder.text() == tr("album.page.details.waiting")
    assert details.body.isHidden()


@pytest.mark.usefixtures("english")
def test_schedule_helpers_cover_merge_waiting_and_retry() -> None:
    window = AlbumWindow(eligible_at=100.0, preferred_at=200.0, latest_at=300.0)
    album = make_album()
    early = make_snapshot("a", phase=RunPhase.WAITING, paint_at=150.0, album_window=window, album=album)
    assert album_schedule(early, 50.0).kind == "early"
    assert album_schedule(early, 50.0).at == 150.0
    assert render_album_schedule(album_schedule(early, 50.0), 50.0) == "01:40 · can run early"
    merged = early.model_copy(update={"paint_at": 250.0})
    assert album_schedule(merged, 50.0).kind == "merged"
    assert render_album_schedule(album_schedule(merged, 50.0), 50.0) == "03:20 · with paint"
    late = early.model_copy(update={"paint_at": 400.0})
    assert album_schedule(late, 50.0).kind == "normal"
    assert album_schedule(late, 50.0).at == 200.0
    assert render_album_schedule(album_schedule(late, 50.0), 50.0) == "02:30"
    waiting_paint = early.model_copy(update={"phase": RunPhase.PAINTING})
    assert album_schedule(waiting_paint, 250.0).kind == "waiting_paint"
    assert render_album_schedule(album_schedule(waiting_paint, 250.0), 250.0) == "Waiting for painting"
    running = early.model_copy(update={"phase": RunPhase.ALBUM})
    assert album_schedule(running, 250.0).kind == "running"
    after_album = running.model_copy(update={"paint_at": 150.0})
    assert paint_schedule(after_album, 250.0).kind == "waiting_album"
    assert render_paint_schedule(paint_schedule(after_album, 250.0), 250.0) == "After album"
    retry = make_snapshot("a", phase=RunPhase.WAITING, paint_at=145.0, paint_retry=True)
    assert paint_schedule(retry, 100.0).kind == "retry"
    assert render_paint_schedule(paint_schedule(retry, 100.0), 100.0) == "Retry 00:45"
    assert album_schedule(make_snapshot("a", album_status=AlbumStatus.NOT_JOINED), 0.0).kind == "not_joined"
    finished = make_snapshot("a", phase=RunPhase.FINISHED, album_status=AlbumStatus.FINISHED)
    assert album_schedule(finished, 0.0).kind == "finished"
    assert paint_schedule(finished, 0.0).kind == "finished"
    failed = make_snapshot("a", phase=RunPhase.ERROR, album_status=AlbumStatus.ERROR)
    assert album_schedule(failed, 0.0).kind == "error"
    assert paint_schedule(make_snapshot("a", phase=RunPhase.STOPPED), 0.0).kind == "stopped"
    assert album_schedule(make_snapshot("a", album_status=AlbumStatus.PENDING), 0.0).kind == "pending"


def test_purchase_explanation_tracks_policy_draft_and_selected_snapshot(page: AlbumPage) -> None:
    page.set_accounts({"u1": "alice"})
    page.load_config(AlbumConfig(users=["alice"], auto_purchase=Balanced(type="balanced", target_hours=3.0)))
    panel = page.settings_panel
    assert "Waiting for an account snapshot" in panel.purchase_explanation.text()
    page.set_snapshot(make_snapshot("alice", phase=RunPhase.WAITING, album=make_album(energy=95, capacity=235)))
    explanation = panel.purchase_explanation.text()
    assert "235" in explanation
    assert "60" in explanation
    assert "180" in explanation
    assert "early threshold 90" in explanation

    panel.target_hours_edit.setText("4")
    explanation = panel.purchase_explanation.text()
    assert "240" in explanation
    assert tr("album.page.explanation.capacity_capped", capacity=235, goal=240, capped=230) in explanation
    assert "early threshold is 115" in explanation

    panel.purchase_mode_combo.setCurrentIndex(2)
    panel.capacity_kind_combo.setCurrentIndex(1)
    panel.target_max_edit.setText("150")
    explanation = panel.purchase_explanation.text()
    assert "Target energy cap is 150" in explanation
    assert "already meets the goal" in explanation

    panel.purchase_mode_combo.setCurrentIndex(0)
    panel.min_energy_edit.setText("70")
    explanation = panel.purchase_explanation.text()
    assert "Minimum production energy is set to 70" in explanation
    assert "preferred threshold 70" in explanation

    page.clear_snapshots()
    assert "Waiting for an account snapshot" in panel.purchase_explanation.text()
    page.set_accounts({})
    assert "Select an account" in panel.purchase_explanation.text()


def test_stale_snapshot_follows_only_its_original_draft_key(page: AlbumPage) -> None:
    page.set_accounts({"u1": "alice", "u2": "bob"})
    page.load_config(AlbumConfig(auto_purchase=Balanced(type="balanced", target_hours=3.0)))
    page.set_runtime_active(True)
    page.set_snapshot(make_snapshot("alice", album=make_album(), paint_at=time.monotonic() + 120))
    page.set_runtime_active(False)
    page.set_accounts({"u1": "renamed", "u2": "bob"})
    page.set_accounts({"u1": "renamed", "u2": "alice"})
    view = page.progress_view
    view.update_clock()
    assert view.rows["u1"].energy_label.text() == "95 / 235"
    assert view.details.name_label.text() == "renamed"
    assert "235" in page.settings_panel.purchase_explanation.text()
    view.rows["u2"].clicked.emit("u2")
    assert view.rows["u2"].energy_label.text() == tr("album.page.value.none")
    assert view.rows["u2"].paint_label.text() == tr("album.page.value.none")
    assert view.details.placeholder.text() == tr("album.page.details.waiting")
    assert view.details.body.isHidden()
    assert "Waiting for an account snapshot" in page.settings_panel.purchase_explanation.text()

    page.rebind_accounts({"u1": "alice"})
    assert view.rows["u1"].task_label.text() == tr("album.page.task.pending")
    assert "Waiting for an account snapshot" in page.settings_panel.purchase_explanation.text()


def test_history_estimate_ticks_while_idle_without_changing_observations(
    page: AlbumPage, qt_app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    page.set_accounts({"u1": "alice"})
    page.load_config(AlbumConfig())
    observed = datetime(2026, 12, 26, 12, tzinfo=UTC)
    start = round(observed.timestamp() * 1000)
    album = make_album(energy=3, capacity=5, observed_at=observed, charge_at=start - 10_500, recharge_seconds=30.5)
    now = start - 60_000
    monkeypatch.setattr("app.gui.album.progress.time_ns", lambda: now * 1_000_000)
    page.set_history({"u1": album})
    qt_app.processEvents()
    row = page.progress_view.rows["u1"]
    details = page.progress_view.details
    assert row.history_label.isVisible()
    assert details.phase_pill.isHidden()
    assert details.updated_label.text() == tr("album.page.details.updated", time=format_observed(observed))
    assert stat_text(page, "estimated_energy") == "3 / 5"
    assert stat_text(page, "time_to_full") == "00:51"
    now = start + 20_000
    page._tick()
    assert stat_text(page, "estimated_energy") == "4 / 5"
    assert stat_text(page, "time_to_full") == "00:31"
    now = start + 300_000
    page._tick()
    assert stat_text(page, "estimated_energy") == "5 / 5"
    assert stat_text(page, "time_to_full") == "00:00"
    assert stat_text(page, "energy") == row.energy_label.text() == "3 / 5"
    assert stat_text(page, "next_album") == row.album_label.text() == tr("album.page.value.none")
    assert not page.is_dirty()


def test_history_preserves_live_task_and_falls_back_after_album_failure(page: AlbumPage, qt_app: QApplication) -> None:
    page.set_accounts({"u1": "alice", "u2": "bob"})
    page.load_config(AlbumConfig(users=["alice"]))
    page.set_history({"u1": make_album(), "u2": make_album(energy=23)})
    page.clear_snapshots()
    page.set_runtime_active(True)
    qt_app.processEvents()
    view = page.progress_view
    row = view.rows["u1"]
    assert view.rows["u2"].energy_label.text() == "23 / 235"
    assert not view.rows["u2"].checkbox.isChecked()
    assert row.history_label.isVisible()
    page.set_snapshot(make_snapshot(phase=RunPhase.PAINTING, album_status=AlbumStatus.INACTIVE))
    assert row.task_label.text() == tr("album.page.phase.painting")
    assert row.paint_label.text() == tr("album.page.time.now")
    assert row.energy_label.text() == "95 / 235"
    assert view.details.album_pill.label.text() == tr("album.page.album_status.inactive")
    assert tr("album.page.details.history_hint") in page.settings_panel.purchase_explanation.text()

    partial = make_album(energy=12, holds=1)
    page.set_snapshot(make_snapshot(phase=RunPhase.ALBUM, album=partial))
    assert row.history_label.isHidden()
    assert stat_text(page, "energy") == "12 / 235"
    assert tr("album.page.details.history_hint") not in page.settings_panel.purchase_explanation.text()
    page.set_snapshot(
        make_snapshot(
            album=partial, album_status=AlbumStatus.ERROR, isolated_album_failure=True, paint_at=time.monotonic() + 60
        )
    )
    assert row.history_label.isVisible()
    assert stat_text(page, "energy") == "95 / 235"
    assert stat_text(page, "last.holds") == "2"
    assert stat_text(page, "next_album") == tr("album.page.album.error")
    page.set_runtime_active(False)
    page._tick()
    assert stat_text(page, "next_paint") == row.paint_label.text() == tr("album.page.value.none")
    assert view.details.phase_pill.isHidden()
    page.clear_snapshots()
    assert row.energy_label.text() == "95 / 235"


def test_reward_limit_tracks_history_and_live_progress(page: AlbumPage) -> None:
    page.set_accounts({"u1": "alice", "u2": "bob"})
    page.load_config(AlbumConfig())
    page.set_history({"u1": make_album(copies=29), "u2": make_album(copies=10)})
    view = page.progress_view
    banner = view.details.reward_limit_banner
    note = view.details.note_label
    row = view.rows["u1"]
    for code in ("zh_CN", "lzh", "en_US"):
        lang.set_language(code)
        page.retranslate()
        assert view.reward_banner.label.text() == tr("album.page.accounts.rewards", limit=25)
        assert not banner.isHidden()
        assert banner.label.text() == tr("album.page.details.reward_limit", copies=29)
        assert note.text() == tr("album.page.details.history_hint")
        assert not row.reward_limit_label.isHidden()
        assert row.reward_limit_label.text() == tr("album.page.accounts.reward_limit", copies=29)
        assert view.rows["u2"].reward_limit_label.isHidden()
        assert stat_text(page, "copies") == "29"

    # Switching off "All accounts" updates guidance for checked vs unchecked accounts.
    view.all_checkbox.setChecked(False)
    assert not banner.isHidden()
    assert banner.label.text() == tr("album.page.details.reward_limit_specified", copies=29)
    row.checkbox.setChecked(False)
    assert banner.isHidden()
    assert tr("album.page.details.reward_limit_excluded", copies=29) in note.text()
    assert tr("album.page.details.history_hint") in note.text()
    assert not row.reward_limit_label.isHidden()

    view.all_checkbox.setChecked(True)
    page.set_runtime_active(True)
    page.set_snapshot(make_snapshot(album=make_album(copies=24)))
    assert banner.isHidden()
    assert note.isHidden()
    assert row.reward_limit_label.isHidden()
    page.set_snapshot(make_snapshot(album=make_album(copies=25)))
    assert not banner.isHidden()
    assert banner.label.text() == tr("album.page.details.reward_limit", copies=25)
    assert note.isHidden()
    assert not row.reward_limit_label.isHidden()
    assert row.reward_limit_label.text() == tr("album.page.accounts.reward_limit", copies=25)


def test_history_follows_draft_only_until_rebind(page: AlbumPage, qt_app: QApplication) -> None:
    page.set_accounts({"u1": "alice", "u2": "bob"})
    page.set_history({"u1": make_album()})
    page.set_accounts({"u1": "renamed", "u2": "alice"})
    view = page.progress_view
    assert view.rows["u1"].energy_label.text() == "95 / 235"
    assert view.rows["u2"].energy_label.text() == tr("album.page.value.none")
    page.resize(700, 500)
    for code in ("zh_CN", "lzh", "en_US"):
        lang.set_language(code)
        page.retranslate()
        qt_app.processEvents()
        assert view.rows["u1"].history_label.text() == tr("album.page.details.history")
        assert view.details.note_label.text() == tr("album.page.details.history_hint")
        assert page.scroll_area.horizontalScrollBar().maximum() == 0
    page.rebind_accounts({"u1": "bob"})
    assert view.rows["u1"].energy_label.text() == tr("album.page.value.none")
    assert view.details.body.isHidden()
    assert tr("album.page.details.history_hint") not in page.settings_panel.purchase_explanation.text()


def test_retranslate_and_layout_scroll(page: AlbumPage, qt_app: QApplication) -> None:
    page.set_accounts({"u1": "alice", "u2": "bob"})
    page.load_config(AlbumConfig(users=["alice"], auto_purchase=Balanced(type="balanced", target_hours=3.0)))
    page.settings_panel.target_hours_edit.setText("4.5")
    page.set_runtime_active(True)
    page.set_snapshot(
        make_snapshot(
            "alice",
            phase=RunPhase.WAITING,
            paint_at=time.monotonic() + 90,
            album=make_album(),
            album_status=AlbumStatus.ACTIVE,
        )
    )
    page.settings_panel.trade_duplicates_switch.setChecked(True)
    previous = lang.get_language()
    try:
        for code in ("zh_CN", "en_US", "lzh"):
            lang.set_language(code)
            page.retranslate()
            assert page.title_label.text() == tr("album.page.title")
            assert page.settings_panel.target_hours_edit.text() == "4.5"
            assert page.settings_panel.trade_duplicates_switch.isChecked()
            assert page.progress_view.rows["u1"].account_label.text() == "alice"
            assert stat_text(page, "energy") == "95 / 235"
            assert page.save_button.text() == tr("album.page.action.save")
        lang.set_language("en_US")
        page.retranslate()
    finally:
        lang.set_language(previous)
        page.retranslate()

    assert page.scroll_area.horizontalScrollBar().maximum() == 0
    page.resize(700, 500)
    qt_app.processEvents()
    assert page.scroll_area.horizontalScrollBar().maximum() == 0
    assert page.scroll_area.verticalScrollBar().maximum() > 0
    page.resize(480, 360)
    qt_app.processEvents()
    assert page.scroll_area.horizontalScrollBar().maximum() > 0
    assert not page.header_card.isHidden()
    assert not page.progress_view.accounts_card.isHidden()
    assert not page.settings_panel.isHidden()


@pytest.mark.usefixtures("english")
def test_format_duration_boundaries() -> None:
    assert format_duration(-5) == "00:00"
    assert format_duration(0) == "00:00"
    assert format_duration(135) == "02:15"
    assert format_duration(3661) == "1:01:01"
    assert format_duration(90061) == tr("album.page.duration.days", days=1, time="01:01:01")
