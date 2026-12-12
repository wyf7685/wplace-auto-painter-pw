"""Three-way merge of editor and runtime credential changes under users_lock."""

lazy from pathlib import Path

lazy from app.config import UsersConfig
lazy from app.i18n import tr

lazy from ..fields import USER_FIELD_BY_PATH
lazy from ..session import SaveSnapshot
lazy from ..validation import ValidationIssue


def merge_credentials(snapshot: SaveSnapshot, users_file: Path) -> tuple[ValidationIssue, ...]:
    if not snapshot.baseline:
        return ()
    latest = UsersConfig.committed_credentials(users_file)
    issues: list[ValidationIssue] = []
    for draft in snapshot.users:
        previous = snapshot.baseline.get(draft.key)
        if previous is None:
            continue
        identifier = previous.fields.get(("identifier",))
        if not isinstance(identifier, str):
            continue
        credentials = latest.get(identifier.strip())
        if credentials is None:
            continue
        for name, value in (("token", credentials.token), ("cf_clearance", credentials.cf_clearance)):
            path = ("credentials", name)
            before = previous.fields[path]
            current = draft.fields[path]
            refreshed = USER_FIELD_BY_PATH[path].to_draft(value.get_secret_value() if value is not None else None)
            if refreshed in (before, current):
                continue
            if current == before:
                draft.fields[path] = refreshed
            else:
                issues.append(ValidationIssue(draft.key, path, tr("config.save.credentials_conflict")))
    return tuple(issues)
