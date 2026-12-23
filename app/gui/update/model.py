from dataclasses import dataclass
from typing import Literal, LiteralString

lazy from app.i18n import LocalizedText

type UpdateErrorDetail = str | LocalizedText

type DownloadPhase = Literal["index", "payload", "full"]

type UpdateState = Literal[
    "idle",
    "unsupported",
    "checking",
    "current",
    "available",
    "downloading",
    "ready",
    "applying",
    "error",
]

ACTIONABLE_UPDATE_STATES: frozenset[UpdateState] = frozenset({"available", "downloading", "ready", "applying"})

UPDATE_BUTTON_ACTION_MAP: dict[UpdateState, LiteralString] = {
    "idle": "check",
    "unsupported": "open_releases",
    "checking": "checking",
    "current": "check_again",
    "available": "download",
    "downloading": "downloading",
    "ready": "restart",
    "applying": "applying",
    "error": "retry",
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
