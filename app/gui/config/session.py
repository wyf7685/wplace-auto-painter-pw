from copy import deepcopy
from dataclasses import dataclass, field

from app.schemas.fields import FieldPath, RawValue
lazy from app.schemas import WplaceCredentials

from .fields import GLOBAL_FIELD_BY_PATH, USER_FIELD_BY_PATH, default_globals, default_user_fields
from .sections import SECTIONS, Section

_MISSING = sentinel("missing")


@dataclass(slots=True)
class UserDraft:
    key: str
    fields: dict[FieldPath, RawValue]
    share_restore: dict[FieldPath, RawValue] = field(default_factory=dict, compare=False, repr=False)


@dataclass(slots=True)
class SaveSnapshot:
    globals: dict[FieldPath, RawValue]
    users: list[UserDraft]


def _account_identifiers(users: list[UserDraft]) -> dict[str, str]:
    identifiers: dict[str, str] = {}
    for user in users:
        value = user.fields.get(("identifier",))
        identifiers[user.key] = value.strip() if isinstance(value, str) else ""
    return identifiers


def sync_user_credentials(users: list[UserDraft], latest: dict[str, WplaceCredentials]) -> None:
    for user in users:
        identifier = user.fields[("identifier",)]
        if not isinstance(identifier, str) or (credentials := latest.get(identifier.strip())) is None:
            continue
        for name, value in (("token", credentials.token), ("cf_clearance", credentials.cf_clearance)):
            path = ("credentials", name)
            user.fields[path] = USER_FIELD_BY_PATH[path].to_draft(
                value.get_secret_value() if value is not None else None
            )


class ConfigEditSession:
    """Pure editable configuration state with stable user keys and dirty baseline."""

    globals: dict[FieldPath, RawValue]
    users: list[UserDraft]
    selected_key: str | None
    _next_user_number: int
    _saved_globals: dict[FieldPath, RawValue]
    _saved_users: list[UserDraft]

    def __init__(self, raw: dict[str, RawValue] | None = None) -> None:
        raw_config = raw if raw is not None else {}
        if not isinstance(raw_config, dict):
            raise TypeError("raw config must be a mapping")

        self.replace_globals(raw_config)
        self.replace_users(raw_config)

    def replace_globals(self, raw_config: dict[str, RawValue]) -> None:
        self.globals = default_globals()
        for spec in GLOBAL_FIELD_BY_PATH.values():
            if spec.persisted and spec.path[0] in raw_config:
                self.globals[spec.path] = spec.to_draft(raw_config[spec.path[0]])

        self._saved_globals = deepcopy(self.globals)

    def replace_users(self, raw_config: dict[str, RawValue]) -> None:
        raw_user_list = raw_config.get("users", [])
        if not isinstance(raw_user_list, (list, tuple)):
            raise TypeError("raw config users must be a list")
        users: list[UserDraft] = []
        for index, raw_user in enumerate(raw_user_list, start=1):
            if not isinstance(raw_user, dict):
                raise TypeError("each raw user must be a mapping")
            fields = {path: "" if spec.required else spec.default for path, spec in USER_FIELD_BY_PATH.items()}
            for spec in USER_FIELD_BY_PATH.values():
                if not spec.persisted:
                    continue
                value = _read_path(raw_user, spec.path)
                if value is not _MISSING:
                    fields[spec.path] = spec.to_draft(value)
            users.append(UserDraft(key=f"user-{index}", fields=fields))

        self.users = users
        self.selected_key: str | None = self.users[0].key if self.users else None
        self._next_user_number = len(self.users) + 1
        self._saved_users = deepcopy(users)

    def adopt_loaded(self, loaded: ConfigEditSession, sections: tuple[Section, ...]) -> None:
        """Take ownership of the loader's drafts and baselines for successful sections only."""
        if Section.GLOBAL in sections:
            self.globals = loaded.globals
            self._saved_globals = loaded._saved_globals
        if Section.USERS in sections:
            self.users = loaded.users
            self._saved_users = loaded._saved_users
            self.selected_key = loaded.selected_key
            self._next_user_number = loaded._next_user_number

    def get_user(self, key: str) -> UserDraft:
        for user in self.users:
            if user.key == key:
                return user
        raise KeyError(key)

    def set_value(self, user_key: str | None, path: FieldPath, value: RawValue) -> None:
        if user_key is None:
            if path not in GLOBAL_FIELD_BY_PATH:
                raise KeyError(path)
            self.globals[path] = deepcopy(value)
            return

        if path not in USER_FIELD_BY_PATH:
            raise KeyError(path)
        self.get_user(user_key).fields[path] = deepcopy(value)

    def add_user(self) -> UserDraft:
        existing_keys = {user.key for user in self.users}
        while True:
            key = f"user-{self._next_user_number}"
            self._next_user_number += 1
            if key not in existing_keys:
                break

        identifiers = {
            value.strip() for user in self.users if isinstance((value := user.fields.get(("identifier",))), str)
        }
        identifier_number = 1
        while f"user-{identifier_number}" in identifiers:
            identifier_number += 1

        user = UserDraft(key=key, fields=default_user_fields(f"user-{identifier_number}"))
        self.users.append(user)
        self.selected_key = key
        return user

    def remove_user(self, key: str) -> None:
        index = next((index for index, user in enumerate(self.users) if user.key == key), None)
        if index is None:
            raise KeyError(key)

        del self.users[index]
        if self.selected_key == key or self.selected_key not in {user.key for user in self.users}:
            self.selected_key = self.users[min(index, len(self.users) - 1)].key if self.users else None

    def snapshot(self, sections: tuple[Section, ...] = SECTIONS) -> SaveSnapshot:
        return SaveSnapshot(
            deepcopy(self.globals) if Section.GLOBAL in sections else {},
            [UserDraft(user.key, deepcopy(user.fields)) for user in self.users] if Section.USERS in sections else [],
        )

    def has_unsaved_changes(self) -> bool:
        return self.has_global_changes() or self.has_users_changes()

    def has_global_changes(self) -> bool:
        return not _same_fields(self.globals, self._saved_globals)

    def has_users_changes(self) -> bool:
        users_before = self._saved_users
        if len(self.users) != len(users_before):
            return True
        return any(
            user.key != saved.key or not _same_fields(user.fields, saved.fields)
            for user, saved in zip(self.users, users_before, strict=True)
        )

    def accounts(self) -> dict[str, str]:
        """Return stable draft keys mapped to normalized current identifiers."""
        return _account_identifiers(self.users)

    def persisted_accounts(self) -> dict[str, str]:
        """Return stable draft keys mapped to normalized saved-baseline identifiers."""
        return _account_identifiers(self._saved_users)

    def sync_credentials(self, latest: dict[str, WplaceCredentials]) -> None:
        sync_user_credentials(self.users, latest)
        sync_user_credentials(self._saved_users, latest)

    def accept_saved_globals(self, snapshot: SaveSnapshot) -> None:
        self._saved_globals = snapshot.globals

    def accept_saved_users(self, snapshot: SaveSnapshot) -> None:
        for user, saved in zip(self.users, snapshot.users, strict=True):
            user.fields[("template", "file_id")] = saved.fields[("template", "file_id")]
            for name in ("token", "cf_clearance"):
                user.fields[("credentials", name)] = saved.fields[("credentials", name)]
            user.fields[("_template_source",)] = ""
            user.share_restore.clear()
            saved.fields[("_template_source",)] = ""
        self._saved_users = snapshot.users


def _same_fields[K](current: dict[K, RawValue], saved: dict[K, RawValue]) -> bool:
    return current.keys() == saved.keys() and all(_same_value(value, saved[key]) for key, value in current.items())


def _same_value(current: RawValue, saved: RawValue) -> bool:
    # JSON booleans and numbers can compare equal but have different validation outcomes.
    if isinstance(current, dict) and isinstance(saved, dict):
        return _same_fields(current, saved)
    if isinstance(current, list) and isinstance(saved, list):
        return len(current) == len(saved) and all(_same_value(a, b) for a, b in zip(current, saved, strict=True))
    return type(current) is type(saved) and current == saved


def _read_path(raw: dict[str, RawValue], path: FieldPath) -> RawValue | _MISSING:
    value: RawValue = raw
    for part in path:
        if not isinstance(value, dict) or part not in value:
            return _MISSING
        value = value[part]
    return value
