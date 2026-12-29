from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from app.wplace.album import AlbumConfig
from app.wplace.album.model import END, START, AlbumResponse, Player
from app.wplace.album.purchase import FINAL_ROUND, Purchase, energy_goal, next_delay, plan_purchase

CORE = ("tools", "luck", "cell", "recharge", "coins", "bonus", "festive")


def policy(kind: str, **options: object) -> AlbumConfig:
    return AlbumConfig.model_validate({"auto_purchase": {"type": kind, **options}})


def snapshot(at: datetime = START + timedelta(days=3), **fields: object) -> AlbumResponse:
    values = {
        "energy": 0,
        "gold": 1000,
        "bar": 0,
        "clicks": 10,
        "packs": 0,
        "copies": 1,
        "stock": {},
        "placed": [],
        "upgrades": list(CORE),
        "mice": 2,
    }
    return AlbumResponse(
        now=int(at.timestamp() * 1000), day=(at - START).days + 1, me=Player.model_validate(values | fields)
    )


@pytest.mark.parametrize("options", [{}, {"target_hours": 3, "target_max": 200}, {"target_hours": 0}])
def test_capacity_requires_one_unambiguous_target(options: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        policy("capacity", **options)


def test_disabled_policy_does_not_spend_or_change_wakeup() -> None:
    state = snapshot(upgrades=[])
    assert state.me is not None
    config = AlbumConfig(min_energy=5)
    assert plan_purchase(config, state, "production") is None
    assert plan_purchase(config, state, "surplus") is None
    assert next_delay(config, state.me, START) == 270


def test_unlocks_use_server_day_and_recheck_prerequisites() -> None:
    config = policy("balanced")
    for index, item in enumerate(CORE):
        state = snapshot(upgrades=list(CORE[:index]))
        purchase = plan_purchase(config, state, "production")
        assert purchase is not None
        assert purchase.item == item
    state = snapshot(upgrades=list(CORE[:3]))
    state.day = 1
    assert plan_purchase(config, state, "production") is None
    state.day = 2
    assert plan_purchase(config, state, "production") == Purchase(item="coins", price=65)
    state.day = 3
    assert plan_purchase(config, state, "production") == Purchase(item="recharge", price=125)


def test_reserve_upcoming_upgrade_except_before_album_reset() -> None:
    config = policy("balanced", target_hours=6, retain_gold=10)
    fields = {"upgrades": ["tools", "luck", *(["cell"] * 4)], "gold": 69, "copies": 0}
    early = snapshot(START, **fields)
    late = snapshot(START + timedelta(hours=23), **fields)
    cell = Purchase(item="cell", price=40)
    assert plan_purchase(config, early, "surplus") == cell
    assert plan_purchase(config, late, "surplus") is None
    assert plan_purchase(config, late, "reset") == cell
    assert plan_purchase(policy("balanced", target_hours=6, retain_gold=30), late, "reset") is None


def test_balanced_reset_ignores_capacity_goal_but_preserves_reserve_and_event_limits() -> None:
    config = policy("balanced", retain_gold=10)
    fields = {"copies": 0, "upgrades": ["cell"] * 20, "mice": 0}
    state = snapshot(FINAL_ROUND, gold=130, **fields)
    assert plan_purchase(config, state, "reset") == Purchase(item="cell", price=120)
    assert plan_purchase(config, snapshot(FINAL_ROUND, gold=129, **fields), "reset") is None
    assert plan_purchase(config, snapshot(FINAL_ROUND, energy=1, **fields), "reset") is None
    assert plan_purchase(config, snapshot(FINAL_ROUND, feverEnergy=1, **fields), "reset") is None
    assert plan_purchase(config, snapshot(END, **fields), "reset") is None
    capped = snapshot(copies=0, upgrades=[*CORE, *(["cell"] * 19)])
    assert plan_purchase(config, capped, "surplus") == Purchase(item="cell", price=120)
    assert plan_purchase(policy("capacity", target_max=400), capped, "reset") is None


def test_first_book_extra_cells_fund_next_unlock_before_spending() -> None:
    at = START + timedelta(hours=36)
    config = policy("balanced")
    upgrades = ["tools", "luck", "coins", *(["cell"] * 8)]
    state = snapshot(at, copies=0, upgrades=upgrades, gold=275, bar=8)
    player = state.me
    assert player is not None
    packs = 0
    for price in range(60, 80, 5):
        assert plan_purchase(config, state, "surplus") == Purchase(item="cell", price=price)
        player.upgrades.append("cell")
        player.gold += 45 - price
        gained, player.bar = divmod(player.bar + 15, 17)
        packs += gained
    assert (player.capacity, player.gold, packs) == (280, 185, 4)
    assert plan_purchase(config, state, "surplus") is None
    player.gold = 125 + 80
    assert plan_purchase(config, state, "surplus") == Purchase(item="cell", price=80)
    assert plan_purchase(policy("balanced", retain_gold=1), state, "surplus") is None
    assert plan_purchase(config, state, "production") is None
    assert plan_purchase(policy("capacity", target_max=220), state, "surplus") is None
    last = snapshot(END - timedelta(days=1), copies=0, upgrades=[*CORE, *(["cell"] * 11)])
    assert plan_purchase(config, last, "surplus") is None
    assert plan_purchase(config, last, "reset") == Purchase(item="cell", price=80)


@pytest.mark.parametrize(
    ("day", "skills", "limit"),
    [(3, (), 130), (4, ("bonus", "festive"), 160)],
)
def test_first_book_cell_pack_cost_boundary(day: int, skills: tuple[str, ...], limit: int) -> None:
    config = policy("balanced")
    upgrades = ["tools", "luck", "coins", "recharge", *skills, *(["cell"] * ((limit - 20) // 5))]
    state = snapshot(START + timedelta(days=day - 1), copies=0, upgrades=upgrades)
    assert plan_purchase(config, state, "surplus") == Purchase(item="cell", price=limit)
    assert state.me is not None
    state.me.upgrades.append("cell")
    assert plan_purchase(config, state, "surplus") is None
    assert plan_purchase(config, state, "reset") == Purchase(item="cell", price=limit + 5)


def test_first_book_prioritizes_festive_over_extra_capacity() -> None:
    config = policy("balanced")
    upgrades = ["tools", "luck", "coins", "recharge", "bonus", *(["cell"] * 25)]
    assert plan_purchase(config, snapshot(copies=0, upgrades=upgrades, gold=145), "surplus") is None
    state = snapshot(copies=0, upgrades=upgrades, gold=160)
    assert plan_purchase(config, state, "surplus") == Purchase(item="festive", price=160)


def test_mice_precede_capacity_but_not_production_or_fever() -> None:
    config = policy("balanced")
    state = snapshot(mice=1)
    assert plan_purchase(config, state, "production") is None
    assert plan_purchase(config, state, "surplus") == Purchase(item="mouse", price=150)
    assert plan_purchase(config, snapshot(mice=1, feverEnergy=30), "surplus") is None
    assert plan_purchase(config, snapshot(), "surplus") == Purchase(item="cell", price=25)


@pytest.mark.parametrize("target", [{"target_max": 100}, {"target_hours": 1}])
def test_capacity_met_without_first_cell(target: dict[str, int]) -> None:
    config = policy("capacity", **target)
    upgrades = ["tools", "luck", "coins", "bonus", "festive"]
    first = snapshot(copies=0, upgrades=upgrades, gold=20)
    assert plan_purchase(config, first, "production") is None
    assert plan_purchase(config, first, "surplus") is None
    assert plan_purchase(config, first, "reset") is None
    later = snapshot(upgrades=upgrades, gold=125)
    assert plan_purchase(config, later, "production") is None
    assert plan_purchase(config, later, "surplus") == Purchase(item="packs", price=100)


def test_capacity_skips_only_unreachable_skills_and_reserves() -> None:
    config = policy("capacity", target_max=100)
    state = snapshot(upgrades=["tools", "luck"])
    assert plan_purchase(config, state, "production") == Purchase(item="coins", price=65)
    before_unlock = snapshot(START + timedelta(hours=47), upgrades=["tools", "luck", "coins"], gold=100)
    assert plan_purchase(config, before_unlock, "surplus") == Purchase(item="packs", price=100)
    expanded = snapshot(upgrades=["tools", "luck", "cell"])
    assert plan_purchase(config, expanded, "production") == Purchase(item="recharge", price=125)


@pytest.mark.parametrize(
    "config",
    [
        policy("capacity", target_max=101),
        policy("capacity", target_hours=1.51),
        policy("balanced", target_hours=1),
        policy("packs"),
    ],
)
def test_first_cell_remains_a_production_upgrade(config: AlbumConfig) -> None:
    state = snapshot(upgrades=["tools", "luck"], gold=20)
    cell = Purchase(item="cell", price=20)
    assert plan_purchase(config, state, "production") == cell
    assert plan_purchase(config, state, "surplus") == cell
    assert plan_purchase(config, state, "reset") == cell


def test_capacity_tracks_prestige_and_is_capped_for_scheduling() -> None:
    config = policy("balanced", target_hours=4)
    player = snapshot(copies=5).me
    assert player is not None
    assert energy_goal(config, player) == 488
    assert next_delay(config, player, START) == pytest.approx(115 * 29.524)
    player.upgrades.extend(["cell"] * 25)
    assert player.capacity == 490
    assert next_delay(config, player, START) == pytest.approx(488 * 29.524)
    assert energy_goal(policy("packs"), player) == 50


def test_shop_requires_completed_album_and_respects_budget_and_targets() -> None:
    config = policy("packs", retain_gold=100)
    assert plan_purchase(config, snapshot(copies=0), "surplus") == Purchase(item="cell", price=25)
    assert plan_purchase(config, snapshot(packs=1), "surplus") is None
    assert plan_purchase(config, snapshot(gold=199), "surplus") is None
    assert plan_purchase(config, snapshot(gold=1099), "surplus") == Purchase(item="packs", price=100)
    ten = Purchase(item="packs", price=1000, count=10)
    assert plan_purchase(config, snapshot(gold=1100), "surplus") == ten
    assert plan_purchase(policy("capacity", target_max=115), snapshot(), "surplus") == ten
    assert (
        plan_purchase(policy("capacity", target_max=115, buy_packs_after_target=False), snapshot(), "surplus") is None
    )


@pytest.mark.parametrize(
    ("placed", "limit", "reserve"), [(45, 375, 1500), (47, 375, 1500), (48, 500, 1000), (49, 500, 1000)]
)
def test_premium_cell_price_and_pack_budget(placed: int, limit: int, reserve: int) -> None:
    config = policy("balanced", retain_gold=50, target_hours=8)
    state = snapshot(
        copies=10,
        placed=list(map(str, range(placed))),
        upgrades=[*CORE, *(["cell"] * ((limit - 25) // 5))],
        gold=limit + reserve + 50,
    )
    assert state.me is not None
    bulk = Purchase(item="packs", price=1000, count=10)
    assert plan_purchase(config, state, "liquidation") == Purchase(item="cell", price=limit)
    state.me.gold -= 1
    assert plan_purchase(config, state, "liquidation") == bulk
    state.me.gold += 1000
    state.me.upgrades.append("cell")
    assert plan_purchase(config, state, "liquidation") == bulk


def test_premium_requires_late_book_and_respects_production_and_deadline() -> None:
    config = policy("balanced", target_hours=8)
    state = snapshot(copies=10, placed=list(map(str, range(44))), upgrades=[*CORE, *(["cell"] * 58)], gold=3000)
    player = state.me
    assert player is not None
    bulk = Purchase(item="packs", price=1000, count=10)
    assert plan_purchase(config, state, "liquidation") == bulk
    player.placed.add("44")
    assert plan_purchase(policy("balanced", target_mice=3), state, "liquidation") == Purchase(item="mouse", price=250)
    player.copies = 5
    assert plan_purchase(config, state, "liquidation") == bulk
    player.copies = 10
    assert plan_purchase(config, state, "production") is None
    assert plan_purchase(config, state, "surplus") == bulk
    assert plan_purchase(policy("packs"), state, "liquidation") == bulk
    assert plan_purchase(policy("capacity", target_max=985), state, "liquidation") == bulk
    player.fever_energy = 150
    assert plan_purchase(config, state, "liquidation") is None
    player.fever_until = state.now + 10000
    assert plan_purchase(config, state, "liquidation") is None
    player.fever_energy = 0
    state.now = int(FINAL_ROUND.timestamp() * 1000) - 1
    assert plan_purchase(policy("balanced", target_hours=9), state, "liquidation") == bulk
    assert plan_purchase(config, state, "liquidation") == Purchase(item="cell", price=315)
    state.now += 1
    assert plan_purchase(config, state, "liquidation") == bulk


@pytest.mark.parametrize(("copies", "cells"), [(1, 40), (3, 26)])
def test_later_books_prefer_packs_over_expensive_capacity(copies: int, cells: int) -> None:
    config = policy("balanced", retain_gold=50)
    upgrades = ["tools", "luck", "coins", *(["cell"] * cells)]
    state = snapshot(START + timedelta(days=1), copies=copies, upgrades=upgrades, placed=[str(i) for i in range(49)])
    assert state.me is not None
    assert plan_purchase(config, state, "production") is None
    for gold, count in [(1650, 10), (1050, 10), (1049, 1), (150, 1), (149, 0)]:
        state.me.gold = gold
        expected = Purchase(item="packs", price=100 * count, count=count) if count else None
        assert plan_purchase(config, state, "surplus") == expected


@pytest.mark.parametrize(("copies", "limit"), [(1, 160), (3, 175), (5, 190), (8, 220), (10, 250), (25, 250)])
def test_later_books_use_rounded_and_capped_click_income(copies: int, limit: int) -> None:
    upgrades = [*CORE, *(["cell"] * ((limit - 20) // 5 - 1))]
    state = snapshot(upgrades=upgrades, copies=copies, gold=limit + 50)
    config = policy("balanced", retain_gold=50)
    cell = Purchase(item="cell", price=limit)
    single = Purchase(item="packs", price=100)
    assert plan_purchase(config, state, "production") == cell
    assert plan_purchase(config, state, "surplus") == cell
    assert plan_purchase(policy("packs"), state, "surplus") == single
    assert plan_purchase(policy("capacity", target_max=400), state, "surplus") == single
    assert state.me is not None
    state.me.upgrades.append("cell")
    state.me.gold = 1050
    assert plan_purchase(config, state, "production") is None
    assert plan_purchase(config, state, "surplus") == Purchase(item="packs", price=1000, count=10)


def test_later_books_respect_capacity_goal_unlock_budget_and_last_day() -> None:
    config = policy("balanced", retain_gold=50)
    state = snapshot(START + timedelta(hours=47), gold=305, upgrades=["tools", "luck", "coins", *(["cell"] * 22)])
    assert plan_purchase(config, state, "surplus") == Purchase(item="cell", price=130)
    assert state.me is not None
    state.me.gold -= 1
    assert plan_purchase(config, state, "surplus") == Purchase(item="packs", price=100)
    state.me.upgrades.append("cell")
    state.me.gold = 500
    assert plan_purchase(policy("balanced", target_hours=10), state, "surplus") == Purchase(item="cell", price=135)
    last = snapshot(END - timedelta(days=1), upgrades=[*CORE, *(["cell"] * 19)], gold=600)
    assert plan_purchase(config, last, "surplus") == Purchase(item="packs", price=100)


def test_final_day_and_last_wakeup() -> None:
    config = policy("balanced")
    state = snapshot(END - timedelta(days=1))
    assert state.me is not None
    assert plan_purchase(config, state, "surplus") == Purchase(item="packs", count=10, price=1000)
    assert next_delay(config, state.me, FINAL_ROUND - timedelta(minutes=7)) == 420
    assert next_delay(config, state.me, FINAL_ROUND) is None
    late = snapshot(FINAL_ROUND, upgrades=["tools", "cell", "luck", "coins"])
    assert plan_purchase(config, late, "production") is None
    assert plan_purchase(config, snapshot(END), "surplus") is None


@pytest.mark.parametrize("count", [1, 10])
def test_pack_reset_requires_matching_completion_and_delivery(count: int) -> None:
    order = Purchase(item="packs", count=count, price=100 * count)
    before = snapshot(gold=order.price + 500).me
    assert before is not None
    response = snapshot(gold=0, copies=2)
    opens = [{} for _ in range(count - 1)] + [{"albums": 1}]
    response.result = {"opens": opens}
    order.verify(before, response)
    for invalid in ([], [*opens, {}]):
        response.result = {"opens": invalid}
        with pytest.raises(RuntimeError, match="pack delivery"):
            order.verify(before, response)
    for invalid in ([{}] * count, [{"albums": 2}]):
        response.result = {"opens": invalid}
        with pytest.raises(RuntimeError, match="Unconfirmed album reset"):
            order.verify(before, response)
    for invalid in ([{"albums": True}], [None]):
        response.result = {"opens": invalid}
        with pytest.raises(RuntimeError, match="Invalid album completion count"):
            order.verify(before, response)
    response = snapshot(gold=0, copies=2, packs=1)
    response.result = {"opens": opens}
    with pytest.raises(RuntimeError, match="pack delivery"):
        order.verify(before, response)
    for gold, copies in [(0, 1), (10, 2)]:
        response = snapshot(gold=gold, copies=copies)
        response.result = {"opens": opens}
        with pytest.raises(RuntimeError, match="gold balance"):
            order.verify(before, response)


def test_purchase_verifies_debit_and_delivery() -> None:
    player = snapshot().me
    assert player is not None
    order = Purchase(item="packs", count=10, price=1000)
    response = snapshot(gold=0)
    response.result = {"opens": [{}] * 10}
    order.verify(player, response)
    response.result = {"opens": [{}] * 9}
    with pytest.raises(RuntimeError, match="Unconfirmed"):
        order.verify(player, response)
    with pytest.raises(RuntimeError, match="gold balance"):
        Purchase(item="mouse", price=250).verify(player, snapshot(gold=800, mice=3))
    with pytest.raises(RuntimeError, match="Unconfirmed"):
        Purchase(item="cell", price=25).verify(player, snapshot(gold=975))
