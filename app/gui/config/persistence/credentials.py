"""Three-way merge of editor and runtime credential changes under users_lock."""

lazy import json
lazy from pathlib import Path

lazy from app.i18n import tr

lazy from ..fields import USER_FIELD_BY_PATH
lazy from ..session import ConfigEditSession
lazy from ..validation import ValidationIssue


def merge_credentials(snapshot: ConfigEditSession, users_file: Path) -> tuple[ValidationIssue, ...]:
    baseline = {user.key: user for user in snapshot.baseline_users()}
    if not baseline:
        return ()

    # The normal document reader can migrate templates. Preflight must never write.
    try:
        document = json.loads(users_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ()
    if not isinstance(document, dict) or not isinstance(document.get("users", []), list):
        raise TypeError("Invalid users document")
    latest = {
        user["identifier"]: user.get("credentials")
        for user in document.get("users", [])
        if isinstance(user, dict) and isinstance(user.get("identifier"), str)
    }

    issues: list[ValidationIssue] = []
    for draft in snapshot.users:
        previous = baseline.get(draft.key)
        if previous is None:
            continue
        identifier = previous.fields.get(("identifier",))
        if not isinstance(identifier, str):
            continue
        credentials = latest.get(identifier)
        if not isinstance(credentials, dict):
            continue
        for name in ("token", "cf_clearance"):
            path = ("credentials", name)
            before = previous.fields[path]
            current = draft.fields[path]
            refreshed = USER_FIELD_BY_PATH[path].to_draft(credentials.get(name, ""))
            if refreshed in (before, current):
                continue
            if current == before:
                draft.fields[path] = refreshed
            else:
                issues.append(ValidationIssue(draft.key, path, tr("config.save.credentials_conflict")))
    return tuple(issues)
