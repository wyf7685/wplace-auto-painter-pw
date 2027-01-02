"""Per-account paint observations and immutable run snapshots."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal, override

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.i18n import TranslatableEnum
from app.schemas.wplace import Charges
lazy from app.schemas import UserConfig, WplaceUserInfo


class PaintPhase(TranslatableEnum, tr_prefix="progress.phase"):
    QUEUED = "queued"
    STARTING = "starting"
    RUNNING = "running"
    WAITING = "waiting"
    FINISHED = "finished"
    STOPPED = "stopped"
    FAILED = "failed"


class PaintOperation(TranslatableEnum, tr_prefix="progress.operation"):
    OPEN_BROWSER = "open_browser"
    READ_ACCOUNT = "read_account"
    CALCULATE_DIFF = "calculate_diff"
    PREPARE_PIXELS = "prepare_pixels"
    PAINT = "paint"
    VERIFY = "verify"
    SUBMIT = "submit"
    PURCHASE = "purchase"


class WaitReason(TranslatableEnum, tr_prefix="progress.wait"):
    LOW_BALANCE = "low_balance"
    BLOCKED = "blocked"
    INTERVAL = "interval"
    RETRY = "retry"


class AccountObservation(BaseModel, frozen=True):
    model_config = ConfigDict(hide_input_in_errors=True)

    id: int
    name: str
    level: float = Field(ge=0, allow_inf_nan=False)
    pixels_painted: int = Field(ge=0)
    droplets: int = Field(ge=0)
    charges: Charges
    observed_at: AwareDatetime


class PaintResources(BaseModel, frozen=True):
    model_config = ConfigDict(hide_input_in_errors=True)

    observation: AccountObservation
    pending: bool = False


class PaintSessionStats(BaseModel, frozen=True):
    batches: int = 0
    pixels: int = 0
    last_pixels: int = 0
    last_at: AwareDatetime | None = None
    purchases: int = 0
    retries: int = 0


class PaintSnapshot(BaseModel, frozen=True):
    identifier: str
    minimum: int
    phase: PaintPhase
    operation: PaintOperation | None = None
    reason: WaitReason | None = None
    deadline: float | None = Field(default=None, allow_inf_nan=False)
    resources: PaintResources | None = None
    stats: PaintSessionStats = PaintSessionStats()


type ProgressCallback = Callable[[PaintSnapshot], None]
type _DispatchOperation = Literal[PaintOperation.SUBMIT, PaintOperation.PURCHASE]


class PaintProgress:
    """The default observer ignores all events and can be shared across sessions."""

    __slots__ = ()

    @staticmethod
    def create(user: UserConfig, callback: ProgressCallback | None) -> PaintProgress:
        if callback is None:
            return NO_PROGRESS
        return _ReportingPaintProgress(user, callback)

    def publish(
        self,
        phase: PaintPhase,
        *,
        operation: PaintOperation | None = None,
        reason: WaitReason | None = None,
        deadline: float | None = None,
    ) -> None:
        pass

    def operation(self, operation: PaintOperation) -> None:
        pass

    def waiting(self, reason: WaitReason, deadline: float) -> None:
        pass

    def observe(self, info: WplaceUserInfo) -> None:
        pass

    def dispatch(self, operation: _DispatchOperation) -> None:
        pass

    def submitted(self, targets: int) -> None:
        pass

    def purchased(self) -> None:
        pass


NO_PROGRESS = PaintProgress()


class _ReportingPaintProgress(PaintProgress):
    """One session's observer. Only immutable projections cross the callback boundary."""

    def __init__(self, user: UserConfig, callback: ProgressCallback) -> None:
        self._identifier = user.identifier
        self._minimum = user.min_paint_charges
        self._callback = callback
        self._resources: PaintResources | None = None
        self._stats = PaintSessionStats()

    @override
    def publish(
        self,
        phase: PaintPhase,
        *,
        operation: PaintOperation | None = None,
        reason: WaitReason | None = None,
        deadline: float | None = None,
    ) -> None:
        self._callback(
            PaintSnapshot(
                identifier=self._identifier,
                minimum=self._minimum,
                phase=phase,
                operation=operation,
                reason=reason,
                deadline=deadline,
                resources=self._resources,
                stats=self._stats,
            )
        )

    @override
    def operation(self, operation: PaintOperation) -> None:
        self.publish(PaintPhase.RUNNING, operation=operation)

    @override
    def waiting(self, reason: WaitReason, deadline: float) -> None:
        if reason is WaitReason.RETRY:
            self._stats = self._stats.model_copy(update={"retries": self._stats.retries + 1})
        self.publish(PaintPhase.WAITING, reason=reason, deadline=deadline)

    @override
    def observe(self, info: WplaceUserInfo) -> None:
        if self._resources is not None and self._resources.observation.id != info.id:
            self._stats = PaintSessionStats()
        self._resources = PaintResources(
            observation=AccountObservation(
                id=info.id,
                name=info.name,
                level=info.level,
                pixels_painted=info.pixels_painted,
                droplets=info.droplets,
                charges=info.charges,
                observed_at=datetime.now(UTC),
            )
        )
        self.operation(PaintOperation.READ_ACCOUNT)

    @override
    def dispatch(self, operation: _DispatchOperation) -> None:
        # Losing the response cannot establish that the server did not apply the request.
        if self._resources is not None:
            self._resources = self._resources.model_copy(update={"pending": True})
        self.operation(operation)

    @override
    def submitted(self, targets: int) -> None:
        self._stats = self._stats.model_copy(
            update={
                "batches": self._stats.batches + 1,
                "pixels": self._stats.pixels + targets,
                "last_pixels": targets,
                "last_at": datetime.now(UTC),
            }
        )
        self.operation(PaintOperation.SUBMIT)

    @override
    def purchased(self) -> None:
        self._stats = self._stats.model_copy(update={"purchases": self._stats.purchases + 1})
        self.operation(PaintOperation.PURCHASE)
