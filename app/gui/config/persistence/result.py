"""Public outcome of a configuration save."""

from dataclasses import dataclass
from typing import Literal

lazy from ..validation import ValidationIssue

type SaveScope = Literal["global", "users", "all", "start"]


@dataclass(frozen=True)
class SaveResult:
    issues: tuple[ValidationIssue, ...] = ()
    saved_scopes: frozenset[Literal["global", "users"]] = frozenset()

    @property
    def success(self) -> bool:
        return not self.issues

    @property
    def error(self) -> str | None:
        return self.issues[0].message if self.issues else None
