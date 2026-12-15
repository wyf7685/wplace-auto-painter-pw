from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal, LiteralString

from pydantic import ValidationError

from app.config import GlobalConfig, UsersConfig
from app.i18n import tr
from app.schemas.fields import FieldKind, FieldPath, RawValue

from .fields import GLOBAL_FIELD_BY_PATH, USER_FIELD_BY_PATH, FieldSpec
from .fields.codecs import PurchaseValueError
from .session import ConfigEditSession, SaveSnapshot, UserDraft


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    user_key: str | None
    path: FieldPath
    message: str
    code: Literal["identifier_duplicate"] | None = None


@dataclass(frozen=True, slots=True)
class ValidationResult[T]:
    config: T | None
    issues: tuple[ValidationIssue, ...]

    @property
    def success(self) -> bool:
        return self.config is not None and not self.issues


def _display_identifier(user: UserDraft, index: int) -> str:
    value = user.fields.get(("identifier",))
    if isinstance(value, str) and value.strip():
        return value.strip()
    return f"user-{index + 1}"


def _read_user_field(user: UserDraft, spec: FieldSpec) -> RawValue:
    return user.fields.get(spec.path, spec.default)


def _set_path(target: dict[str, Any], path: FieldPath, value: RawValue) -> None:
    parent = target
    for part in path[:-1]:
        child = parent.get(part)
        if not isinstance(child, dict):
            child = {}
            parent[part] = child
        parent = child
    parent[path[-1]] = value


def _field_for_location(specs: Iterable[FieldSpec], location: tuple[Any, ...]) -> FieldSpec | None:
    parts = tuple(str(part) for part in location)
    candidates = [spec for spec in specs if len(spec.path) <= len(parts) and parts[: len(spec.path)] == spec.path]
    return max(candidates, key=lambda spec: len(spec.path), default=None)


def _decode_message(spec: FieldSpec, raw: RawValue, identifier: str) -> str:
    if spec.path == ("identifier",) and isinstance(raw, str) and not raw.strip():
        return tr("config.validation.identifier_empty")
    if spec.path == ("credentials", "token") and isinstance(raw, str) and not raw.strip():
        return tr("config.validation.token_empty", identifier=identifier)
    if spec.path == ("template", "file_id") and isinstance(raw, str) and not raw.strip():
        return tr("config.validation.template_file_id_empty", identifier=identifier)
    if spec.kind in {FieldKind.INT, FieldKind.OPTIONAL_INT}:
        return tr("config.validation.integer_required", field=tr(spec.label_key))
    if spec.kind == FieldKind.COORDS:
        if isinstance(raw, str) and not raw.strip():
            return tr("config.validation.template_coords_empty", identifier=identifier)
        return tr("config.validation.template_coords_invalid", identifier=identifier)
    if spec.kind == FieldKind.AREA:
        return tr("config.validation.selected_area_format")
    return tr("config.validation.invalid_value", detail=tr(spec.label_key))


_PROXY_MESSAGES: dict[str, LiteralString] = {
    "proxy_https": "config.validation.proxy_https",
    "proxy_scheme": "config.validation.proxy_scheme",
    "proxy_host": "config.validation.proxy_host",
    "proxy_port": "config.validation.proxy_port",
    "proxy_components": "config.validation.proxy_components",
    "proxy_characters": "config.validation.proxy_characters",
    "proxy_format": "config.validation.proxy_format",
}


def _model_message(spec: FieldSpec | None, identifier: str, message: str, path: FieldPath, error_type: str) -> str:
    if spec is None:
        return tr("config.validation.user_invalid", identifier=identifier, detail=message)
    if spec.path == ("proxy",) and (proxy_key := _PROXY_MESSAGES.get(error_type)):
        return tr(proxy_key)
    if spec.path == ("identifier",) and "identifier cannot be empty" in message.lower():
        return tr("config.validation.identifier_empty")
    if spec.path in {("min_paint_charges",), ("max_paint_charges",)}:
        if error_type == "greater_than":
            return tr("config.validation.positive_integer", field=tr(spec.label_key))
        if spec.path == ("max_paint_charges",) and error_type == "value_error":
            return tr("config.validation.max_charges_too_low", identifier=identifier)
    if spec.kind == FieldKind.PURCHASE and len(path) > len(spec.path):
        label = tr(spec.text_key("label", path[-1]))
        key = "nonnegative_integer" if error_type == "greater_than_equal" else "integer_required"
        return tr("config.validation." + key, field=label)
    if spec.path == ("credentials", "token"):
        if "empty" in message.lower():
            return tr("config.validation.token_empty", identifier=identifier)
        return tr("config.validation.invalid_value", detail=tr(spec.label_key))
    if spec.path == ("template", "file_id"):
        if "empty" in message.lower():
            return tr("config.validation.template_file_id_empty", identifier=identifier)
        return tr("config.validation.template_file_id_invalid")
    if spec.kind == FieldKind.COORDS:
        return tr("config.validation.template_coords_invalid", identifier=identifier)
    if spec.kind == FieldKind.AREA:
        lowered = message.lower()
        if "x/y" in lowered:
            return tr("config.validation.selected_area_origin", identifier=identifier)
        if "width/height" in lowered or "width" in lowered or "height" in lowered:
            return tr("config.validation.selected_area_size", identifier=identifier)
        return tr("config.validation.selected_area_format")
    return tr("config.validation.invalid_value", detail=tr(spec.label_key))


def _fallback(spec: FieldSpec, user_index: int | None = None) -> RawValue:
    if spec.path == ("min_paint_charges",):
        # A failed minimum must stay out of ValidationInfo.data when checking the maximum.
        return None
    if spec.path == ("identifier",) and user_index is not None:
        return f"__invalid_user_{user_index + 1}__"
    try:
        return spec.to_config(spec.default)
    except TypeError, ValueError:
        return None


def _editable_path(path: FieldPath) -> FieldPath:
    return ("_template_source",) if path == ("template", "file_id") else path


def _append_model_issues(
    session: ConfigEditSession | SaveSnapshot,
    error: ValidationError,
    issues: list[ValidationIssue],
    conversion_failures: set[tuple[str | None, FieldPath]],
    duplicate_identifiers_found: bool,
) -> None:
    for error_item in error.errors(include_url=False, include_context=False, include_input=False):
        location = tuple(error_item.get("loc", ()))
        message = str(error_item.get("msg") or tr("config.validation.invalid_value", detail=""))
        user_key: str | None = None
        relative: tuple[str, ...] = ()
        specs = GLOBAL_FIELD_BY_PATH.values()

        if len(location) >= 2 and location[0] == "users" and isinstance(location[1], int):
            index = location[1]
            if not 0 <= index < len(session.users):
                continue
            user_key = session.users[index].key
            relative = tuple(str(part) for part in location[2:])
            specs = USER_FIELD_BY_PATH.values()
        else:
            relative = tuple(str(part) for part in location)

        spec = _field_for_location(specs, relative)
        path = spec.path if spec is not None else ()
        if spec is not None and spec.kind == FieldKind.PURCHASE and relative[-1] in {"target_max", "retain_droplets"}:
            path = (*spec.path, relative[-1])
        if (user_key, spec.path if spec is not None else path) in conversion_failures:
            continue
        if duplicate_identifiers_found and not location and "duplicate user identifier" in message.lower():
            continue

        if user_key is None:
            identifier = ""
        else:
            index = next(i for i, user in enumerate(session.users) if user.key == user_key)
            identifier = _display_identifier(session.users[index], index)
        if spec is None and user_key is None:
            friendly_message = tr("config.validation.invalid_value", detail=message.removeprefix("Value error, "))
        else:
            friendly_message = _model_message(spec, identifier, message, path, str(error_item.get("type", "")))
        issues.append(ValidationIssue(user_key=user_key, path=_editable_path(path), message=friendly_message))


def duplicate_identifier_issues(session: ConfigEditSession | SaveSnapshot) -> tuple[ValidationIssue, ...]:
    """Check related names without decoding unrelated draft fields."""
    identifiers: dict[str, list[str]] = defaultdict(list)
    for user in session.users:
        value = user.fields.get(("identifier",))
        if isinstance(value, str) and (identifier := value.strip()):
            identifiers[identifier].append(user.key)

    issues: list[ValidationIssue] = []
    for identifier, keys in identifiers.items():
        if len(keys) > 1:
            message = tr("config.validation.identifier_duplicate", identifier=identifier)
            issues.extend(ValidationIssue(key, ("identifier",), message, code="identifier_duplicate") for key in keys)
    return tuple(issues)


def validate_globals(session: ConfigEditSession | SaveSnapshot) -> ValidationResult[GlobalConfig]:
    return _validate_globals(session, GLOBAL_FIELD_BY_PATH.values())


def _validate_globals(
    session: ConfigEditSession | SaveSnapshot, specs: Iterable[FieldSpec]
) -> ValidationResult[GlobalConfig]:
    issues: list[ValidationIssue] = []
    conversion_failures: set[tuple[str | None, FieldPath]] = set()
    config_payload: dict[str, Any] = {}

    for spec in specs:
        raw = session.globals.get(spec.path, spec.default)
        try:
            value = spec.to_config(raw)
        except TypeError, ValueError:
            conversion_failures.add((None, spec.path))
            issues.append(
                ValidationIssue(
                    user_key=None,
                    path=spec.path,
                    message=tr("config.validation.invalid_value", detail=tr(spec.label_key)),
                )
            )
            value = _fallback(spec)
        _set_path(config_payload, spec.path, value)

    try:
        config = GlobalConfig.model_validate(config_payload)
    except ValidationError as error:
        _append_model_issues(session, error, issues, conversion_failures, False)
        config = None
    return ValidationResult(None if issues else config, tuple(issues))


def validate_users(session: ConfigEditSession | SaveSnapshot) -> ValidationResult[UsersConfig]:
    return _validate_users(session, USER_FIELD_BY_PATH.values())


def _validate_users(
    session: ConfigEditSession | SaveSnapshot, specs: Iterable[FieldSpec]
) -> ValidationResult[UsersConfig]:
    issues: list[ValidationIssue] = []
    conversion_failures: set[tuple[str | None, FieldPath]] = set()
    user_payloads: list[dict[str, Any]] = []
    for index, user in enumerate(session.users):
        identifier = _display_identifier(user, index)
        payload: dict[str, Any] = {}
        for spec in specs:
            raw = _read_user_field(user, spec)
            try:
                value = spec.to_config(raw)
            except PurchaseValueError as error:
                for name in error.fields:
                    message = tr("config.validation.integer_required", field=tr(spec.text_key("label", name)))
                    issues.append(ValidationIssue(user.key, (*spec.path, name), message))
                value = error.decoded
            except TypeError, ValueError:
                conversion_failures.add((user.key, spec.path))
                issues.append(
                    ValidationIssue(user.key, _editable_path(spec.path), _decode_message(spec, raw, identifier))
                )
                value = _fallback(spec, index)

            if spec.persisted:
                _set_path(payload, spec.path, value)

        user_payloads.append(payload)

    duplicate_issues = duplicate_identifier_issues(session)
    issues.extend(duplicate_issues)

    config_payload = {"users": user_payloads}
    try:
        config = UsersConfig.model_validate(config_payload)
    except ValidationError as error:
        _append_model_issues(session, error, issues, conversion_failures, bool(duplicate_issues))
        config = None

    if issues:
        return ValidationResult(config=None, issues=tuple(issues))
    return ValidationResult(config=config, issues=())


_CHARGE_PATHS = (("min_paint_charges",), ("max_paint_charges",))


def validate_field(
    session: ConfigEditSession, key: str | None, path: FieldPath, current: tuple[ValidationIssue, ...]
) -> tuple[ValidationIssue, ...]:
    """Refresh only the edited constraint, without reading files or decoding other drafts."""
    if key is None:
        issues = _validate_globals(session, (GLOBAL_FIELD_BY_PATH[path],)).issues
        paths = (path,)
    else:
        user = session.get_user(key)
        paths = _CHARGE_PATHS if path in _CHARGE_PATHS else (path,)
        if path in {("_template_source",), ("selected_area",)} and any(
            issue.user_key == key and issue.path == path for issue in current
        ):
            # Unedited fields can still carry image checks from the last save.
            return current
        if path == ("_template_source",):
            if user.fields[path]:
                return current
            specs = (USER_FIELD_BY_PATH[("template", "file_id")],)
        elif path[0] == "auto_purchase":
            specs = (USER_FIELD_BY_PATH[("auto_purchase",)],)
        else:
            specs = tuple(USER_FIELD_BY_PATH[item] for item in paths)
        issues = _validate_users(SaveSnapshot({}, [user]), specs).issues

    def matches(issue: ValidationIssue) -> bool:
        return issue.user_key == key and any(issue.path[: len(item)] == item for item in paths)

    # Partial user payloads also report missing required fields outside this constraint.
    updated = tuple(issue for issue in issues if matches(issue))
    identifiers = path == ("identifier",)
    if identifiers:
        updated += duplicate_identifier_issues(session)

    def affected(issue: ValidationIssue) -> bool:
        return matches(issue) or (identifiers and issue.code == "identifier_duplicate")

    if tuple(issue for issue in current if affected(issue)) == updated:
        return current
    retained = tuple(issue for issue in current if not affected(issue))
    return retained + updated
