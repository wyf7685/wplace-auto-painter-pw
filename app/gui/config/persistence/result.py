"""Public outcome of a configuration save."""

from dataclasses import dataclass

lazy from ..validation import ValidationIssue


@dataclass(frozen=True)
class SaveResult:
    issues: tuple[ValidationIssue, ...] = ()

    @property
    def success(self) -> bool:
        return not self.issues

    @property
    def error(self) -> str | None:
        return self.issues[0].message if self.issues else None
