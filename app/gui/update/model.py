from dataclasses import dataclass
from typing import LiteralString

from app.i18n import TranslatableEnum
lazy from app.i18n import LocalizedText
lazy from app.update import DownloadPhase

type UpdateErrorDetail = str | LocalizedText


class UpdateState(TranslatableEnum, tr_prefix="update.state"):
    IDLE = "idle"
    UNSUPPORTED = "unsupported"
    CHECKING = "checking"
    CURRENT = "current"
    AVAILABLE = "available"
    DOWNLOADING = "downloading"
    READY = "ready"
    APPLYING = "applying"
    ERROR = "error"

    def intermediate_tr_key(self) -> LiteralString | None:
        if self not in UPDATE_TARGET_STATES:
            return None
        return f"update.intermediate.{self.value}"


class UpdatePhase(TranslatableEnum, tr_prefix="update.state"):
    """Display-only phases that do not change the controller state."""

    VERIFYING = "verifying"

    def intermediate_tr_key(self) -> LiteralString:
        return f"update.intermediate.{self.value}"


class UpdateAction(TranslatableEnum, tr_prefix="update.action"):
    CHECK = "check"
    OPEN_RELEASES = "open_releases"
    CHECKING = "checking"
    CHECK_AGAIN = "check_again"
    DOWNLOAD = "download"
    DOWNLOADING = "downloading"
    VERIFYING = "verifying"
    RESTART = "restart"
    APPLYING = "applying"
    RETRY = "retry"


UPDATE_TARGET_STATES = frozenset(
    {UpdateState.AVAILABLE, UpdateState.DOWNLOADING, UpdateState.READY, UpdateState.APPLYING}
)
CHECKABLE_UPDATE_STATES = frozenset({UpdateState.IDLE, UpdateState.CURRENT, UpdateState.ERROR, UpdateState.AVAILABLE})

UPDATE_BUTTON_ACTION_MAP: dict[UpdateState, UpdateAction] = {
    UpdateState.IDLE: UpdateAction.CHECK,
    UpdateState.UNSUPPORTED: UpdateAction.OPEN_RELEASES,
    UpdateState.CHECKING: UpdateAction.CHECKING,
    UpdateState.CURRENT: UpdateAction.CHECK_AGAIN,
    UpdateState.AVAILABLE: UpdateAction.DOWNLOAD,
    UpdateState.DOWNLOADING: UpdateAction.DOWNLOADING,
    UpdateState.READY: UpdateAction.RESTART,
    UpdateState.APPLYING: UpdateAction.APPLYING,
    UpdateState.ERROR: UpdateAction.RETRY,
}


@dataclass(frozen=True, slots=True)
class UpdateSnapshot:
    state: UpdateState
    version: str = ""
    release_notes: str = ""
    latest_version: str = ""
    release_url: str = ""


def is_intermediate(version: str, latest_version: str) -> bool:
    return bool(version and latest_version and version != latest_version)


@dataclass(frozen=True, slots=True)
class DownloadProgress:
    downloaded: int
    total: int
    bytes_per_second: float | None = None
    phase: DownloadPhase | None = None

    @property
    def verifying(self) -> bool:
        return self.total > 0 and self.downloaded == self.total

    @property
    def percent(self) -> int:
        if self.total <= 0:
            return 0
        return max(0, min(100, self.downloaded * 100 // self.total))
