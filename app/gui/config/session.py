from copy import deepcopy
from dataclasses import dataclass
from typing import cast

from app.schemas.fields import FieldPath, RawValue

from .fields import GLOBAL_FIELD_BY_PATH, USER_FIELD_BY_PATH, default_globals, default_user_fields

_MISSING = sentinel("missing")


@dataclass(slots=True)
class UserDraft:
    key: str
    fields: dict[FieldPath, RawValue]


class ConfigEditSession:
    """Pure editable configuration state with stable user keys and dirty baseline."""

    def __init__(self, raw: dict[str, RawValue] | None = None) -> None:
        raw_config = raw if raw is not None else {}
        if not isinstance(raw_config, dict):
            raise TypeError("raw config must be a mapping")

        self.globals: dict[FieldPath, RawValue] = default_globals()
        for spec in GLOBAL_FIELD_BY_PATH.values():
            if spec.persisted and spec.path[0] in raw_config:
                self.globals[spec.path] = spec.to_draft(raw_config[spec.path[0]])

        raw_users = raw_config.get("users", _MISSING)
        if raw_users is _MISSING:
            raw_user_list: list[RawValue] = []
        elif isinstance(raw_users, (list, tuple)):
            raw_user_list = list(raw_users)
        else:
            raise TypeError("raw config users must be a list")

        self.users: list[UserDraft] = []
        for index, raw_user in enumerate(raw_user_list, start=1):
            if not isinstance(raw_user, dict):
                raise TypeError("each raw user must be a mapping")
            fields = {path: "" if spec.required else spec.default for path, spec in USER_FIELD_BY_PATH.items()}
            for spec in USER_FIELD_BY_PATH.values():
                if not spec.persisted:
                    continue
                value = _read_path(raw_user, spec.path)
                if value is not _MISSING:
                    fields[spec.path] = spec.to_draft(cast("RawValue", value))
            self.users.append(UserDraft(key=f"user-{index}", fields=fields))

        if not self.users:
            self.users.append(UserDraft(key="user-1", fields=default_user_fields("user-1")))

        self.selected_key: str | None = self.users[0].key
        self._next_user_number = len(self.users) + 1
        self._baseline = self._state()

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
        if len(self.users) == 1:
            raise ValueError("at least one user must remain")

        del self.users[index]
        if self.selected_key == key or self.selected_key not in {user.key for user in self.users}:
            self.selected_key = self.users[min(index, len(self.users) - 1)].key

    def snapshot(self) -> ConfigEditSession:
        """Return a deep, isolated copy, retaining keys, selection, and baseline."""
        snapshot = object.__new__(ConfigEditSession)
        snapshot.globals = deepcopy(self.globals)
        snapshot.users = deepcopy(self.users)
        snapshot.selected_key = self.selected_key
        snapshot._next_user_number = self._next_user_number
        snapshot._baseline = deepcopy(self._baseline)
        return snapshot

    def has_unsaved_changes(self) -> bool:
        globals_before, users_before = self._baseline
        if len(self.users) != len(users_before) or not _same_fields(self.globals, globals_before):
            return True
        return any(
            user.key != key or not _same_fields(user.fields, fields)
            for user, (key, fields) in zip(self.users, users_before, strict=True)
        )

    def accept_saved(self, snapshot: ConfigEditSession) -> None:
        for user, saved in zip(self.users, snapshot.users, strict=True):
            user.fields[("template", "file_id")] = saved.fields[("template", "file_id")]
            user.fields[("_template_source",)] = ""
        self._baseline = self._state()

    def _state(self) -> tuple[dict[FieldPath, RawValue], tuple[tuple[str, dict[FieldPath, RawValue]], ...]]:
        return deepcopy(self.globals), tuple((user.key, deepcopy(user.fields)) for user in self.users)


def _same_fields[K](current: dict[K, RawValue], saved: dict[K, RawValue]) -> bool:
    return current.keys() == saved.keys() and all(_same_value(value, saved[key]) for key, value in current.items())


def _same_value(current: RawValue, saved: RawValue) -> bool:
    # JSON booleans and numbers can compare equal but have different validation outcomes.
    if isinstance(current, dict) and isinstance(saved, dict):
        return _same_fields(current, saved)
    if isinstance(current, list) and isinstance(saved, list):
        return len(current) == len(saved) and all(_same_value(a, b) for a, b in zip(current, saved, strict=True))
    return type(current) is type(saved) and current == saved


def _read_path(raw: dict[str, RawValue], path: FieldPath) -> RawValue | object:
    value: RawValue = raw
    for part in path:
        if not isinstance(value, dict) or part not in value:
            return _MISSING
        value = value[part]
    return value
