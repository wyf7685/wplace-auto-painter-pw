"""Public outcome of a configuration save."""

from dataclasses import dataclass
from typing import Literal

lazy from ..session import ConfigEditSession
lazy from ..validation import ValidationIssue

type Section = Literal["global", "users"]
type SaveIntent = Literal["global", "users", "all", "start"]


@dataclass(frozen=True, slots=True)
class SaveRequest:
    intent: SaveIntent
    write: tuple[Section, ...]
    runtime_active: bool

    @property
    def check(self) -> tuple[Section, ...]:
        return ("global", "users") if self.intent == "start" else self.write

    @classmethod
    def resolve(cls, session: ConfigEditSession, intent: SaveIntent, *, runtime_active: bool = False) -> SaveRequest:
        if intent in ("global", "users"):
            return cls(intent, (intent,), runtime_active)
        sections: list[Section] = []
        if session.has_global_changes():
            sections.append("global")
        if session.has_users_changes():
            sections.append("users")
        return cls(intent, tuple(sections), runtime_active)


@dataclass(frozen=True)
class SaveResult:
    issues: tuple[ValidationIssue, ...] = ()
    saved_scopes: frozenset[Section] = frozenset()

    @property
    def success(self) -> bool:
        return not self.issues

    @property
    def error(self) -> str | None:
        return self.issues[0].message if self.issues else None
