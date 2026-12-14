from dataclasses import dataclass
from typing import Literal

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


@dataclass(frozen=True, slots=True)
class UpdateSnapshot:
    state: UpdateState
    version: str = ""
    release_notes: str = ""
    latest_version: str = ""
    release_url: str = ""
