"""Decide one album purchase at a time from the latest server snapshot."""

import math
from datetime import datetime, timedelta
from typing import Protocol

from pydantic import BaseModel

from .config import AlbumConfig, Balanced, Capacity, Packs
from .model import ALBUM_SIZE, END, START, AlbumResponse, Player, PurchasePhase
lazy from .feedback.trace import current

FINAL_ROUND = END - timedelta(minutes=5)
CELL_ENERGY = 15
PACK_PRICE = 100
BULK_PACKS = 10


class Purchase(BaseModel, frozen=True):
    item: str
    price: int
    count: int = 1

    def verify(self, before: Player, response: AlbumResponse) -> None:
        after = response.me
        if after is None:
            raise RuntimeError("Missing player after purchase")
        if self.item == "packs" and after.copies > before.copies:
            self._verify_reset(before, after, response.opens)
            return
        if before.gold - after.gold != self.price:
            raise RuntimeError(f"Unexpected gold balance after buying {self.item}")
        if self.item == "mouse":
            confirmed = after.mice == before.mice + 1
        elif self.item == "packs":
            # The auto-opener can consume purchased packs immediately.
            opens = response.opens
            confirmed = opens is not None and len(opens) + after.packs - before.packs == self.count
        else:
            confirmed = after.upgrades.count(self.item) == before.upgrades.count(self.item) + 1
        if not confirmed:
            raise RuntimeError(f"Unconfirmed {self.item} purchase; check the account before retrying")

    def _verify_reset(self, before: Player, after: Player, opens: list[object] | None) -> None:
        # Completion clears gold in the purchase response. Require independent delivery and reset evidence.
        if before.gold < self.price or after.gold != 0:
            raise RuntimeError("Unexpected gold balance after album reset")
        # A reset may end a bulk purchase before every requested pack opens.
        if not opens or len(opens) > self.count or after.packs != before.packs:
            raise RuntimeError("Unconfirmed pack delivery during album reset")
        completed = 0
        for pack in opens:
            albums = pack.get("albums", 0) if isinstance(pack, dict) else None
            if type(albums) is not int or albums < 0:
                raise RuntimeError("Invalid album completion count")
            completed += albums
        if completed != after.copies - before.copies:
            raise RuntimeError("Unconfirmed album reset during pack purchase")


# Priority, unlock day and prerequisite are independent: a locked skill never blocks today's purchases.
_SKILLS = (
    (Purchase(item="tools", price=5), 1, None),
    (Purchase(item="luck", price=30), 1, None),
    (Purchase(item="cell", price=20), 1, None),
    (Purchase(item="recharge", price=125), 3, "cell"),
    (Purchase(item="coins", price=65), 2, "tools"),
    (Purchase(item="bonus", price=125), 4, "coins"),
    (Purchase(item="festive", price=160), 4, "luck"),
)


def cell_price(player: Player) -> int:
    return 20 + 5 * player.upgrades.count("cell")


class EnergyState(Protocol):
    @property
    def capacity(self) -> int: ...

    @property
    def recharge_seconds(self) -> float: ...


def energy_goal(config: AlbumConfig, player: EnergyState) -> int:
    policy = config.auto_purchase
    if policy is None or isinstance(policy, Packs):
        return config.min_energy
    if policy.target_hours is not None:
        return math.ceil(policy.target_hours * 3600 / player.recharge_seconds)
    assert isinstance(policy, Capacity)
    assert policy.target_max is not None
    return policy.target_max


def threshold(config: AlbumConfig, player: EnergyState, *, early: bool) -> int:
    goal = min(energy_goal(config, player), player.capacity - 5)
    return (goal + 1) // 2 if early else goal


def next_delay(config: AlbumConfig, player: Player, now: datetime) -> float | None:
    delay = player.wait_seconds(energy_goal(config, player))
    if config.auto_purchase is None:
        return delay if now + timedelta(seconds=delay) < END else None
    if now >= FINAL_ROUND:
        return None
    return min(delay, (FINAL_ROUND - now).total_seconds())


def _base_gold(player: Player) -> int:
    for skill, gold in (("bonus", 4), ("coins", 3), ("tools", 2)):
        if skill in player.upgrades:
            return gold
    return 1


def _cell_value(player: Player) -> float:
    # Value fractional pack progress, ignoring Fever and the permanent capacity gain.
    taps = 15 if "festive" in player.upgrades else 17 if "luck" in player.upgrades else 20
    gold_per_click = math.floor(_base_gold(player) * 1.1 ** min(player.copies, 10))
    return CELL_ENERGY * gold_per_click + PACK_PRICE * CELL_ENERGY / taps


def _liquidation_cell(player: Player, price: int, budget: int, value: float) -> bool:
    # Keep enough for a bulk order, plus five singles while more than two stickers are missing.
    missing = ALBUM_SIZE - len(player.placed)
    if not 1 <= missing <= 5 or player.packs:
        return False
    multiplier, packs = (2, BULK_PACKS) if missing <= 2 else (1.5, BULK_PACKS + 5)
    return price <= multiplier * value and budget - price >= packs * PACK_PRICE


def _pays_back(skill: Purchase, player: Player, remaining: float) -> bool:
    # Conservative break-even estimate: ignore future Fever and prestige gains.
    taps = player.energy + int(remaining / player.recharge_seconds)
    if skill.item == "cell":
        return remaining >= player.capacity * player.recharge_seconds
    if skill.item == "recharge":
        return remaining / player.recharge_seconds * 0.2 * _base_gold(player) >= skill.price
    if skill.item in ("luck", "festive"):
        old, new = (20, 17) if skill.item == "luck" else (17, 15)
        return taps * (1 / new - 1 / old) * PACK_PRICE >= skill.price
    return taps >= skill.price


def should_liquidate(policy: Balanced, state: AlbumResponse, *, active: bool) -> bool:
    player = state.me
    if not player or not player.copies or player.packs or state.day is None or state.fever:
        return False
    placed = len(player.placed)
    if placed < 40 or not START <= state.time < END:
        return False
    # Once the shop is open, spend down to the last affordable pack in this book.
    available = player.gold - policy.retain_gold
    if active:
        return available >= PACK_PRICE
    if placed >= 48:
        return available >= 500
    return available >= (1000 if placed >= 45 else 1500)


def plan_purchase(config: AlbumConfig, state: AlbumResponse, phase: PurchasePhase) -> Purchase | None:
    policy, player = config.auto_purchase, state.me
    if policy is None or player is None or state.fever or state.day is None:
        return None
    now = state.time
    if not START <= now < END:
        return None
    trace = current()
    available = player.gold - policy.retain_gold
    if available <= 0:
        return None
    if phase == "reset" and not player.copies and isinstance(policy, Balanced):
        # Gold resets, but capacity survives. Drain each refill before pricing the next cell.
        if trace:
            trace.purchase_reason = "first_album_liquidation"
        if player.energy:
            return None
        price = cell_price(player)
        return Purchase(item="cell", price=price) if available >= price else None
    remaining = (END - now).total_seconds()
    goal = energy_goal(config, player)
    horizon = now + timedelta(seconds=player.target(goal) * player.recharge_seconds)
    reserve = 0
    optional_reserve = 0
    reset = phase in ("reset", "liquidation")
    skip_first_cell = isinstance(policy, Capacity) and "cell" not in player.upgrades and player.capacity >= goal
    for skill, day, parent in _SKILLS:
        if skill.item in player.upgrades:
            continue
        # Don't reserve gold for recharge when its prerequisite won't be bought.
        if skip_first_cell and (skill.item == "cell" or parent == "cell"):
            continue
        if day > state.day:
            if not reset and START + timedelta(days=day - 1) <= horizon:
                reserve += skill.price
            elif day == state.day + 1:
                # Discretionary first-book cells must also leave the next day's unlocks funded.
                optional_reserve += skill.price
            continue
        if parent and parent not in player.upgrades:
            continue
        if not _pays_back(skill, player, remaining):
            continue
        if available >= skill.price:
            return skill
        if not reset:
            if trace:
                trace.purchase_reason = "insufficient_gold"
            return None

    available -= reserve
    if trace:
        trace.reserve = reserve
    # Liquidation converts at-risk gold into energy even on the last day.
    premium = phase == "liquidation" and now < FINAL_ROUND
    if (
        isinstance(policy, Balanced)
        and (remaining > 86400 or premium)
        and player.capacity >= goal
        and player.mice >= policy.target_mice
        and (player.copies or phase == "surplus")
    ):
        budget = available if player.copies else available - optional_reserve
        price = cell_price(player)
        if trace and not player.copies:
            trace.optional_reserve = optional_reserve
        if budget >= price:
            value = _cell_value(player)
            if remaining > 86400 and price <= value:
                if trace:
                    trace.purchase_reason = "capacity_cost_efficient"
                return Purchase(item="cell", price=price)
            if premium and _liquidation_cell(player, price, budget, value):
                if trace:
                    trace.purchase_reason = "capacity_liquidation_premium"
                return Purchase(item="cell", price=price)
        if trace:
            trace.purchase_reason = "capacity_too_expensive" if budget >= price else "insufficient_gold"
    if phase == "production":
        return None
    if player.mice < policy.target_mice and remaining >= player.capacity * player.recharge_seconds:
        price = 50 + 100 * player.mice
        if available >= price:
            return Purchase(item="mouse", price=price)
        if not reset:
            return None

    if isinstance(policy, Packs):
        expand = not player.copies
    else:
        expand = player.capacity < goal and not (isinstance(policy, Balanced) and remaining <= 86400)
    if expand and remaining >= player.capacity * player.recharge_seconds:
        if trace:
            trace.purchase_reason = "capacity_below_target"
        price = cell_price(player)
        return Purchase(item="cell", price=price) if available >= price else None
    if isinstance(policy, Capacity) and (not policy.buy_packs_after_target or player.capacity < goal):
        return None
    if not player.copies or player.packs or available < PACK_PRICE:
        return None
    count = BULK_PACKS if available >= BULK_PACKS * PACK_PRICE else 1
    return Purchase(item="packs", price=count * PACK_PRICE, count=count)
