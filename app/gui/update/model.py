from dataclasses import dataclass
from typing import Literal, LiteralString

lazy from app.i18n import LocalizedText

type UpdateErrorDetail = str | LocalizedText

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


def download_percent(downloaded: int, total: int) -> int:
    return max(0, min(100, round(downloaded * 100 / total))) if total > 0 else 0
