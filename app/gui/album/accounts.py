"""Participation selection state and shared validation notices for the album page."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, LiteralString

from app.i18n import tr

__all__ = ["AlbumIssue", "ParticipationMode", "ParticipationState"]

type ParticipationMode = Literal["all", "specified"]
type _AccountRef = tuple[Literal["key", "id"], str]


@dataclass(frozen=True, slots=True)
class AlbumIssue:
    """One localized draft validation notice rendered inline by album widgets."""

    key: LiteralString
    field: str | None = None
    params: tuple[tuple[str, object], ...] = ()

    def message(self) -> str:
        return tr(self.key, **dict(self.params))


class ParticipationState:
    """Track all-account vs. explicit account selection using stable draft keys.

    Explicit selections keep their order and unresolved identifiers so saving never
    silently widens the scope to every account.
    """

    def __init__(self) -> None:
        self._accounts: dict[str, str] = {}
        self._all = True
        self._refs: list[_AccountRef] = []
        self._awaiting_accounts = False

    @property
    def mode(self) -> ParticipationMode:
        return "all" if self._all else "specified"

    @property
    def accounts(self) -> Mapping[str, str]:
        return self._accounts.copy()

    @property
    def selected_keys(self) -> frozenset[str]:
        if self._all:
            return frozenset()
        return frozenset(value for kind, value in self._refs if kind == "key")

    @property
    def unresolved(self) -> tuple[str, ...]:
        if self._all:
            return ()
        return tuple(value for kind, value in self._refs if kind == "id")

    def _identifier_index(self) -> dict[str, str]:
        index: dict[str, str] = {}
        for key, identifier in self._accounts.items():
            index.setdefault(identifier, key)
        return index

    def load(self, users: list[str] | None) -> None:
        self._refs = []
        # The album can arrive before the first account list. Resolve it once,
        # never against subsequent keystrokes in the identifier editor.
        self._awaiting_accounts = users is not None and not self._accounts
        if users is None:
            self._all = True
            return
        self._all = False
        index = self._identifier_index()
        for identifier in users:
            key = index.get(identifier)
            self._refs.append(("key", key) if key is not None else ("id", identifier))

    def set_accounts(self, accounts: Mapping[str, str]) -> None:
        """Update the stable key map while preserving selected keys across renames."""
        if self._awaiting_accounts and accounts:
            self.rebind(accounts)
            return
        new_accounts = {str(key): str(identifier) for key, identifier in accounts.items()}
        for index, (kind, value) in enumerate(self._refs):
            if kind == "key" and value not in new_accounts:
                self._refs[index] = ("id", self._accounts[value])
        self._accounts = new_accounts

    def rebind(self, accounts: Mapping[str, str]) -> None:
        """Remap explicit selections by identifier after stable draft keys are rebuilt."""
        self._awaiting_accounts = False
        new_accounts = {str(key): str(identifier) for key, identifier in accounts.items()}
        old_accounts = self._accounts
        self._accounts = new_accounts
        if self._all:
            self._refs = []
            return
        index = self._identifier_index()
        refs: list[_AccountRef] = []
        for kind, value in self._refs:
            identifier = old_accounts.get(value, value) if kind == "key" else value
            key = index.get(identifier)
            refs.append(("key", key) if key is not None else ("id", identifier))
        self._refs = refs

    def set_all(self, all_accounts: bool) -> None:
        if all_accounts:
            self._all = True
            self._refs = []
            return
        if self._all:
            self._all = False
            self._refs = [("key", key) for key in self._accounts]

    def toggle_key(self, key: str, selected: bool) -> None:
        if self._all or key not in self._accounts:
            return
        if selected:
            if not any(kind == "key" and value == key for kind, value in self._refs):
                for index, ref in enumerate(self._refs):
                    if ref == ("id", self._accounts[key]):
                        self._refs[index] = ("key", key)
                        return
                self._refs.append(("key", key))
        else:
            self._refs = [ref for ref in self._refs if not (ref[0] == "key" and ref[1] == key)]

    def remove_unresolved(self, identifier: str) -> None:
        if self._all:
            return
        for index, (kind, value) in enumerate(self._refs):
            if kind == "id" and value == identifier:
                del self._refs[index]
                return

    def to_users(self) -> list[str] | None:
        if self._all:
            return None
        users: list[str] = []
        for kind, value in self._refs:
            if kind == "key":
                users.append(self._accounts.get(value, value))
            else:
                users.append(value)
        return users

    def raw_state(self) -> tuple[object, ...]:
        if self._all:
            return ("all",)
        users = self.to_users()
        assert users is not None
        return ("specified", tuple(users))

    def issues(self) -> tuple[AlbumIssue, ...]:
        if self._all:
            return ()
        users = self.to_users() or []
        if not users:
            return (AlbumIssue("album.page.error.no_accounts", field="accounts"),)
        issues: list[AlbumIssue] = []
        reported_missing: set[str] = set()
        for identifier in self.unresolved:
            if identifier in reported_missing:
                continue
            reported_missing.add(identifier)
            issues.append(
                AlbumIssue(
                    "album.page.error.missing_account",
                    field="accounts",
                    params=(("identifier", identifier),),
                )
            )
        seen: set[str] = set()
        reported_duplicates: set[str] = set()
        for identifier in users:
            if identifier in seen and identifier not in reported_duplicates:
                reported_duplicates.add(identifier)
                issues.append(
                    AlbumIssue(
                        "album.page.error.duplicate_account",
                        field="accounts",
                        params=(("identifier", identifier),),
                    )
                )
            seen.add(identifier)
        return tuple(issues)
