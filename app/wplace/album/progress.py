"""Immutable per-account progress snapshots for the Christmas Album."""

from collections.abc import Callable, Iterable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.i18n import TranslatableEnum

from .model import AlbumResponse
from .task import AlbumWindow


class RunPhase(TranslatableEnum, tr_prefix="album.page.phase"):
    STARTING = "starting"
    PAINTING = "painting"
    ALBUM = "album"
    WAITING = "waiting"
    FINISHED = "finished"
    ERROR = "error"
    STOPPED = "stopped"


class AlbumStatus(TranslatableEnum, tr_prefix="album.page.album_status"):
    PENDING = "pending"
    ACTIVE = "active"
    FINISHED = "finished"
    NOT_JOINED = "not_joined"
    ERROR = "error"
    INACTIVE = "inactive"


RARITY_ORDER = ("common", "rare", "epic", "legendary")
# Sticker tiers from the downloaded site chunk (Bon0XJCU.js, `sections[].stickers`).
RARITY_STICKERS: tuple[tuple[str, ...], ...] = (
    (
        "ball",
        "bell",
        "cane",
        "sock",
        "cookie",
        "gift",
        "mug",
        "donut",
        "nut",
        "snowman",
        "sprout",
        "pizza",
        "popsicle",
        "cactus",
        "sloth",
        "bunny",
        "mouse",
        "helper",
        "owl",
        "ghost",
    ),
    (
        "bear",
        "house",
        "tree",
        "globe",
        "mitten",
        "crab",
        "flamingo",
        "shark",
        "elf",
        "robot",
        "pickle",
        "wheel",
        "bee",
        "king",
        "penguin",
    ),
    ("drum", "sled", "deer", "train", "mail", "snail", "crown", "wizard", "phoenix", "star"),
    ("santa", "crystal", "moon", "rex", "disco"),
)
RARITY_TOTALS: tuple[int, ...] = tuple(len(stickers) for stickers in RARITY_STICKERS)
STICKER_RARITY: dict[str, int] = {
    sticker: rarity for rarity, stickers in enumerate(RARITY_STICKERS) for sticker in stickers
}


def rarity_counts(placed: Iterable[str]) -> tuple[int, ...]:
    counts = [0] * len(RARITY_ORDER)
    for sticker in placed:
        rarity = STICKER_RARITY.get(sticker)
        if rarity is not None:
            counts[rarity] += 1
    return tuple(counts)


class AlbumProgress(BaseModel, frozen=True):
    model_config = ConfigDict(hide_input_in_errors=True)

    energy: int
    capacity: int
    gold: int
    packs: int
    placed: int
    copies: int
    mice: int
    clicks: int
    bar: int
    upgrades: tuple[str, ...]
    recharge_seconds: float = Field(ge=0.001, le=60, allow_inf_nan=False)
    observed_at: AwareDatetime
    charge_at: int | None = None
    user_id: int | None = None
    holds: int = 0
    taps: int = 0
    opened: int = 0
    pasted: int = 0
    trades: int = 0
    spent: int = 0
    rarity: tuple[int, ...] = (0, 0, 0, 0)


class UserRunSnapshot(BaseModel, frozen=True):
    identifier: str
    phase: RunPhase
    paint_at: float | None = Field(default=None, allow_inf_nan=False)
    album_window: AlbumWindow | None = None
    album: AlbumProgress | None = None
    album_status: AlbumStatus = AlbumStatus.INACTIVE
    album_user_id: int | None = None
    album_cycle_completed: bool = False
    isolated_album_failure: bool = False
    paint_retry: bool = False


type ProgressCallback = Callable[[UserRunSnapshot], None]


def build_album_progress(
    state: AlbumResponse,
    *,
    user_id: int | None = None,
    holds: int = 0,
    taps: int = 0,
    opened: int = 0,
    pasted: int = 0,
    trades: int = 0,
    spent: int = 0,
) -> AlbumProgress:
    player = state.me
    if player is None:
        raise ValueError("Album state has no joined player")
    return AlbumProgress(
        energy=player.energy,
        capacity=player.capacity,
        gold=player.gold,
        packs=player.packs,
        placed=len(player.placed),
        copies=player.copies,
        mice=player.mice,
        clicks=player.clicks,
        bar=player.bar,
        upgrades=tuple(player.upgrades),
        recharge_seconds=player.recharge_seconds,
        observed_at=state.time,
        charge_at=player.charge_at,
        user_id=user_id,
        holds=holds,
        taps=taps,
        opened=opened,
        pasted=pasted,
        trades=trades,
        spent=spent,
        rarity=rarity_counts(player.placed),
    )


class ProgressTracker:
    """Mutable per-account observer that publishes only immutable snapshots."""

    def __init__(self, identifier: str, callback: ProgressCallback | None = None, *, album: bool = False) -> None:
        self.identifier = identifier
        self._callback = callback
        self._phase = RunPhase.STARTING
        self._paint_at: float | None = None
        self._album_window: AlbumWindow | None = None
        self._album: AlbumProgress | None = None
        self._album_user_id: int | None = None
        self._album_status = AlbumStatus.PENDING if album else AlbumStatus.INACTIVE
        self._isolated_album_failure = False
        self._paint_retry = False

    def snapshot(self, *, album_cycle_completed: bool = False) -> UserRunSnapshot:
        return UserRunSnapshot(
            identifier=self.identifier,
            phase=self._phase,
            paint_at=self._paint_at,
            album_window=self._album_window,
            album=self._album,
            album_status=self._album_status,
            album_user_id=self._album_user_id,
            album_cycle_completed=album_cycle_completed,
            isolated_album_failure=self._isolated_album_failure,
            paint_retry=self._paint_retry,
        )

    def _emit(self) -> None:
        if self._callback is not None:
            self._callback(self.snapshot())

    def starting(self) -> None:
        self._phase = RunPhase.STARTING
        self._paint_at = None
        self._paint_retry = False
        self._emit()

    def begin_paint(self) -> None:
        self._phase = RunPhase.PAINTING
        self._paint_at = None
        self._paint_retry = False
        self._emit()

    def begin_album(self) -> None:
        self._phase = RunPhase.ALBUM
        self._album_window = None
        self._album = None
        self._album_status = AlbumStatus.PENDING
        self._emit()

    def confirm_identity(self, user_id: int) -> None:
        if self._album_user_id is None:
            self._album_user_id = user_id
            self._emit()

    def complete_album_cycle(self) -> None:
        if self._callback is not None:
            self._callback(self.snapshot(album_cycle_completed=True))

    def observe_album(
        self,
        state: AlbumResponse,
        *,
        holds: int = 0,
        taps: int = 0,
        opened: int = 0,
        pasted: int = 0,
        trades: int = 0,
        spent: int = 0,
    ) -> None:
        self._album_status = AlbumStatus.ACTIVE
        if self._callback is None:
            return
        self._album = build_album_progress(
            state,
            user_id=self._album_user_id,
            holds=holds,
            taps=taps,
            opened=opened,
            pasted=pasted,
            trades=trades,
            spent=spent,
        )
        self._emit()

    def not_joined(self) -> None:
        self._album = None
        self._album_status = AlbumStatus.NOT_JOINED
        self._emit()

    def waiting(
        self,
        *,
        paint_at: float | None,
        album_window: AlbumWindow | None,
        paint_retry: bool = False,
    ) -> None:
        self._phase = RunPhase.WAITING
        self._paint_at = paint_at
        self._album_window = album_window
        self._paint_retry = paint_retry
        self._emit()

    def set_paint_at(self, paint_at: float | None) -> None:
        self._paint_at = paint_at

    def set_album_window(self, window: AlbumWindow | None) -> None:
        self._album_window = window

    def album_ended(self) -> None:
        self._album_window = None
        if self._album_status in (AlbumStatus.PENDING, AlbumStatus.ACTIVE):
            self._album_status = AlbumStatus.FINISHED

    def finish(self) -> None:
        self._phase = RunPhase.FINISHED
        self._paint_at = None
        self._album_window = None
        self._paint_retry = False
        if self._album_status in (AlbumStatus.PENDING, AlbumStatus.ACTIVE):
            self._album_status = AlbumStatus.FINISHED
        self._emit()

    def isolated_album_error(self) -> None:
        # This failure has no account-level user_failed notification, even if painting is already done.
        self._isolated_album_failure = True
        self.error(album=True)

    def error(self, *, album: bool = False) -> None:
        self._phase = RunPhase.ERROR
        self._paint_at = None
        self._album_window = None
        self._paint_retry = False
        if album:
            self._album_status = AlbumStatus.ERROR
        self._emit()

    def stopped(self) -> None:
        self._phase = RunPhase.STOPPED
        self._paint_at = None
        self._album_window = None
        self._paint_retry = False
        self._emit()


__all__ = [
    "RARITY_ORDER",
    "RARITY_STICKERS",
    "RARITY_TOTALS",
    "STICKER_RARITY",
    "AlbumProgress",
    "AlbumStatus",
    "ProgressCallback",
    "ProgressTracker",
    "RunPhase",
    "UserRunSnapshot",
    "build_album_progress",
    "rarity_counts",
]
