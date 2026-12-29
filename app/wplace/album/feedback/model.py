"""Typed projections only: no raw payloads, identifiers, local dates or diagnostic text."""

from collections import Counter
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from ..config import AlbumConfig, Balanced, Capacity, Packs
from ..model import START, AlbumResponse, PurchasePhase
from ..progress import STICKER_RARITY

UPGRADES = ("tools", "luck", "cell", "recharge", "coins", "bonus", "festive")
type Upgrade = Literal["tools", "luck", "cell", "recharge", "coins", "bonus", "festive"]
type Item = Upgrade | Literal["packs", "mouse"]
type Mode = Literal["album", "album_once", "combined"]
type Action = Literal["login", "join", "hold", "purchase", "open", "trade", "place", "schedule", "wait"]
type Reason = Literal[
    "upgrade_profitable",
    "capacity_below_target",
    "capacity_cost_efficient",
    "capacity_liquidation_premium",
    "capacity_too_expensive",
    "reserve_for_upgrade",
    "retain_gold",
    "first_album_liquidation",
    "liquidation",
    "buy_single_pack",
    "buy_bulk_packs",
    "fever_priority",
    "energy_available",
    "pack_available",
    "sticker_available",
    "duplicates_available",
    "insufficient_gold",
    "wait_for_energy",
    "target_mice",
    "not_joined",
    "no_offer",
    "blur",
    "pointerup",
    "pointercancel",
    "pointermove",
    "no click progress",
    "released",
    "empty",
    "fever_expired",
    "exhausted",
    "not_available",
    "response_timeout",
    "network_error",
    "http_error",
    "rate_limited",
    "authentication_expired",
    "unexpected_response",
    "purchase_unconfirmed",
    "click_no_progress",
    "hold_recovery_exhausted",
    "cancelled",
    "error",
    "once",
    "event_end",
    "refill",
    "combined",
]
type Kind = Literal[
    "run_started",
    "run_finished",
    "run_cancelled",
    "run_failed",
    "cycle_started",
    "cycle_finished",
    "cycle_cancelled",
    "cycle_failed",
    "scheduled",
    "joined",
    "state_refreshed",
    "decision",
    "hold_started",
    "hold_interrupted",
    "hold_recovered",
    "hold_finished",
    "click_batch",
    "click_failed",
    "pack_opened",
    "sticker_placed",
    "sticker_traded",
    "purchase",
    "purchase_failed",
    "fever_started",
    "fever_finished",
    "album_completed",
]


def _known_sticker(value: str) -> str:
    if value not in STICKER_RARITY:
        raise ValueError("Unknown sticker")
    return value


type Sticker = Annotated[str, AfterValidator(_known_sticker)]


class Record(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True, allow_inf_nan=False)


class FeedbackStats(Record):
    enabled: bool = False
    accounts: int = 0
    cycles: int = 0
    events: int = 0
    size: int = 0
    dropped: int = 0
    failed: bool = False


class Settings(Record):
    min_energy: int
    auto_join: bool
    open_packs: bool
    place_stickers: bool
    trade_duplicates: bool
    policy: Balanced | Capacity | Packs | None = None

    @classmethod
    def capture(cls, config: AlbumConfig) -> Settings:
        return cls(
            min_energy=config.min_energy,
            auto_join=config.auto_join,
            open_packs=config.open_packs,
            place_stickers=config.place_stickers,
            trade_duplicates=config.trade_duplicates,
            policy=config.auto_purchase,
        )


type FeverState = Literal["inactive", "pending", "active"]


class Resources(Record):
    day: int | None = None
    activity_hour: int
    energy: int
    capacity: int
    gold: int
    packs: int
    bar: int
    copies: int
    mice: int
    fever_energy: int
    fever_state: FeverState | None = None
    fever_remaining_ms: int | None = None
    placed: tuple[Sticker, ...]
    stock: dict[Sticker, int]
    upgrades: dict[Upgrade, int]

    @classmethod
    def capture(cls, state: AlbumResponse) -> Resources | None:
        player = state.me
        if player is None:
            return None
        return cls(
            day=state.day,
            activity_hour=(state.now // 1000 - int(START.timestamp())) // 3600,
            energy=player.energy,
            capacity=player.capacity,
            gold=player.gold,
            packs=player.packs,
            bar=player.bar,
            copies=player.copies,
            mice=player.mice,
            fever_energy=player.fever_energy,
            fever_state="inactive" if not state.fever else "active" if player.fever_until else "pending",
            fever_remaining_ms=max(0, player.fever_until - state.now) if player.fever_until else None,
            placed=tuple(sorted(player.placed & STICKER_RARITY.keys())),
            stock={key: n for key, n in player.stock.items() if n and key in STICKER_RARITY},
            upgrades=Counter(key for key in player.upgrades if key in UPGRADES),
        )


class Drop(Record):
    sticker: Sticker
    new: bool | None = None


class Pack(Record):
    stickers: tuple[Drop, ...]
    albums: int | None = None
    fever: bool | None = None

    @classmethod
    def capture(cls, pack: dict[str, object]) -> Pack:
        stickers = pack.get("stickers")
        drops = []
        if isinstance(stickers, list):
            for entry in stickers:
                name = entry.get("sticker") if isinstance(entry, dict) else entry
                if isinstance(name, str) and name in STICKER_RARITY:
                    fresh = entry.get("new") if isinstance(entry, dict) else None
                    drops.append(Drop(sticker=name, new=fresh if isinstance(fresh, bool) else None))
        albums, fever = pack.get("albums"), pack.get("fever")
        return cls(
            stickers=tuple(drops),
            albums=albums if type(albums) is int else None,
            fever=fever if isinstance(fever, bool) else None,
        )


class Event(Record):
    schema_version: Literal[1] = 1
    run_id: UUID
    cycle_id: UUID | None = None
    account_id: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")
    seq: int
    elapsed_ms: int
    run_elapsed_ms: int | None = None
    event: Kind
    mode: Mode | None = None
    accounts: int | None = None
    cycles: int | None = None
    app_commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    strategy_version: int | None = None
    app_version: str | None = Field(default=None, pattern=r"^(?:[0-9]+\.[0-9]+\.[0-9]+|unknown)$")
    settings: Settings | None = None
    initial: bool | None = None
    early: bool | None = None
    target: int | None = None
    recharge_ms: int | None = None
    action: Action | None = None
    reason: Reason | None = None
    purchase_skipped: (
        Literal["insufficient_gold", "reserve_for_upgrade", "retain_gold", "capacity_too_expensive"] | None
    ) = None
    # Stored v1-v3 strategy events must remain readable when exporting old shards.
    phase: PurchasePhase | Literal["reset", "liquidation"] | None = None
    budget: int | None = None
    item: Item | None = None
    count: int | None = None
    price: int | None = None
    received: bool | None = None
    status: int | None = None
    state: Resources | None = None
    before: Resources | None = None
    sticker: Sticker | None = None
    opens: tuple[Pack, ...] | None = None
    clicks: int | None = None
    request_clicks: int | None = None
    request_fever: int | None = None
    fever_state_before: FeverState | None = None
    fever_energy_before: int | None = None
    fever_remaining_ms_before: int | None = None
    gold_delta: int | None = None
    reported_gold: int | None = None
    gold_earned: int | None = None
    gold_cleared: int | None = None
    spent: int | None = None
    holds: int | None = None
    opened: int | None = None
    placed: int | None = None
    trades: int | None = None
    pending: int | None = None
    attempts: int | None = None
    wait_ms: int | None = None
    duration_ms: int | None = None
    delay_seconds: int | None = None
    eligible_seconds: int | None = None
    latest_seconds: int | None = None
