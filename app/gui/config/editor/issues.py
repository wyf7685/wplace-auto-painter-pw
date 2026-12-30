from collections import Counter
from collections.abc import Iterable

from app.schemas.errors import ValidationErrorCode
from app.schemas.fields import FieldPath, RawValue

from ..sections import Section
from ..session import ConfigEditSession
from ..validation import ValidationIssue, duplicate_identifier_issues, validate_field


def _unchanged_purchase_issue(issue: ValidationIssue, previous: RawValue, value: RawValue) -> bool:
    if not isinstance(previous, dict) or not isinstance(value, dict) or len(issue.path) != 2:
        return False
    child = issue.path[1]
    mode = value.get("type")
    active = mode == "max_charges" or (mode == "charges" and child == "retain_droplets")
    return active and previous.get(child) == value.get(child)


class IssueTracker:
    """Track active validation issues and field focus cursor for one editor session."""

    def __init__(self) -> None:
        self._issues: tuple[ValidationIssue, ...] = ()
        self._index = 0

    @property
    def issues(self) -> tuple[ValidationIssue, ...]:
        return self._issues

    def replace_sections(self, sections: tuple[Section, ...], new_issues: Iterable[ValidationIssue]) -> None:
        retained = tuple(
            issue
            for issue in self._issues
            if issue.path and (Section.GLOBAL if issue.user_key is None else Section.USERS) not in sections
        )
        self._issues = tuple(new_issues) + retained
        self._index = 0

    def validate_field(self, session: ConfigEditSession, key: str | None, path: FieldPath) -> bool:
        updated = validate_field(session, key, path, self._issues)
        if updated == self._issues:
            return False
        self._issues = updated
        self._index = 0
        return True

    def apply_field_edit(
        self,
        session: ConfigEditSession,
        key: str | None,
        path: FieldPath,
        previous: RawValue,
        value: RawValue,
    ) -> bool:
        if not self._issues:
            return False
        remaining = tuple(
            issue
            for issue in self._issues
            if issue.user_key != key
            or (
                issue.path[: len(path)] != path
                and not (path == ("_template_source",) and issue.code == "area_no_overlap")
            )
            or _unchanged_purchase_issue(issue, previous, value)
        )
        changed = len(remaining) != len(self._issues)
        self._issues = remaining
        if path == ("identifier",):
            changed = self._refresh_identifier_issues(session) or changed
        return changed

    def remove_user(self, session: ConfigEditSession, key: str) -> None:
        self._issues = tuple(issue for issue in self._issues if issue.user_key != key)
        self._refresh_identifier_issues(session)

    def _refresh_identifier_issues(self, session: ConfigEditSession) -> bool:
        duplicate = ValidationErrorCode.IDENTIFIER_DUPLICATE
        if not any(issue.code is duplicate for issue in self._issues):
            return False
        previous = self._issues
        self._issues = tuple(issue for issue in self._issues if issue.code is not duplicate)
        self._issues += duplicate_identifier_issues(session)
        self._index = 0
        return self._issues != previous

    def error_counts(self) -> Counter[str | None]:
        return Counter(issue.user_key for issue in self._issues if issue.path)

    def global_error_count(self) -> int:
        return sum(issue.user_key is None and bool(issue.path) for issue in self._issues)

    def field_error_count(self) -> int:
        return sum(bool(issue.path) for issue in self._issues)

    def general_messages(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(issue.message for issue in self._issues if not issue.path))

    def for_user(self, key: str | None) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self._issues if issue.user_key == key)

    def next_field_issue(self) -> ValidationIssue | None:
        for offset in range(len(self._issues)):
            issue = self._issues[(self._index + offset) % len(self._issues)]
            if issue.path:
                return issue
        return None

    def mark_focused(self, issue: ValidationIssue) -> None:
        if issue in self._issues:
            self._index = self._issues.index(issue) + 1
