from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal, LiteralString, override

from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from app.config import GlobalConfig, UsersConfig
from app.i18n import tr
from app.schemas.errors import ValidationErrorCode
from app.schemas.fields import FieldKind, FieldPath, RawValue

from .fields import GLOBAL_FIELD_BY_PATH, USER_FIELD_BY_PATH, FieldSpec
from .fields.codecs import PurchaseValueError
from .session import ConfigEditSession, SaveSnapshot, UserDraft


@dataclass(frozen=True, slots=True)
class IssueMessage:
    """Keep nested field labels translatable without retaining drafts or exceptions."""

    key: LiteralString
    params: tuple[tuple[str, str | int | IssueMessage], ...]

    def __init__(self, key: LiteralString, **params: str | int | IssueMessage) -> None:
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "params", tuple(params.items()))

    @override
    def __str__(self) -> str:
        return tr(self.key, **dict(self.params)) if self.params else tr(self.key)


type _IssueCode = ValidationErrorCode | Literal["area_no_overlap"] | None
type _Message = str | IssueMessage | tuple[IssueMessage, ...]


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    user_key: str | None
    path: FieldPath
    _message: _Message
    code: _IssueCode

    def __init__(self, user_key: str | None, path: FieldPath, message: _Message, code: _IssueCode = None) -> None:
        object.__setattr__(self, "user_key", user_key)
        object.__setattr__(self, "path", path)
        object.__setattr__(self, "_message", message)
        object.__setattr__(self, "code", code)

    @property
    def message(self) -> str:
        if isinstance(self._message, tuple):
            return " ".join(map(str, self._message))
        return str(self._message)


@dataclass(frozen=True, slots=True)
class ValidationResult[T]:
    config: T | None
    issues: tuple[ValidationIssue, ...]

    @property
    def success(self) -> bool:
        return self.config is not None and not self.issues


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


_ERROR_MESSAGES: dict[str, LiteralString] = {
    code.value: f"config.validation.{code.value}" for code in ValidationErrorCode
}

_DECODE_MESSAGES: dict[FieldKind, LiteralString] = {
    FieldKind.COORDS: _ERROR_MESSAGES[ValidationErrorCode.COORDS_FORMAT],
    FieldKind.AREA: "config.validation.selected_area_format",
    FieldKind.COLORS: "config.validation.colors_list",
    FieldKind.BOOL: "config.validation.boolean_required",
}

_LABELED_DECODE_MESSAGES: dict[FieldKind, LiteralString] = {
    FieldKind.ENUM: "config.validation.unknown_choice",
    FieldKind.PURCHASE: "config.validation.unknown_choice",
    FieldKind.INT: "config.validation.integer_required",
    FieldKind.OPTIONAL_INT: "config.validation.integer_required",
}


def area_error_message(error_type: str) -> str:
    return tr(_ERROR_MESSAGES.get(error_type, "config.validation.selected_area_format"))


def _decode_message(spec: FieldSpec, error: TypeError | ValueError) -> IssueMessage:
    if isinstance(error, PydanticCustomError) and (key := _ERROR_MESSAGES.get(error.type)):
        return IssueMessage(key)
    if spec.path == ("template", "file_id"):
        return IssueMessage(_ERROR_MESSAGES[ValidationErrorCode.TEMPLATE_FILE_ID_INVALID])
    if key := _DECODE_MESSAGES.get(spec.kind):
        return IssueMessage(key)

    key = _LABELED_DECODE_MESSAGES.get(spec.kind)
    if key is None:
        key = "config.validation.optional_text" if spec.nullable else "config.validation.text_required"
    return IssueMessage(key, field=IssueMessage(spec.label_key))


def _model_message(spec: FieldSpec, path: FieldPath, error_type: str) -> IssueMessage:
    if (key := _ERROR_MESSAGES.get(error_type)) is not None:
        return IssueMessage(key)
    if error_type == "greater_than" and spec.path in _CHARGE_PATHS:
        return IssueMessage("config.validation.positive_integer", field=IssueMessage(spec.label_key))
    if spec.kind == FieldKind.PURCHASE and len(path) > len(spec.path):
        label = IssueMessage(spec.text_key("label", path[-1]))
        key = "nonnegative_integer" if error_type == "greater_than_equal" else "integer_required"
        return IssueMessage("config.validation." + key, field=label)
    return IssueMessage("config.validation.invalid_value", detail=IssueMessage(spec.label_key))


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
        error_type = error_item["type"]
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
        if (
            duplicate_identifiers_found
            and not location
            and error_type == ValidationErrorCode.IDENTIFIER_DUPLICATE.value
        ):
            continue

        if spec is None:
            friendly_message = IssueMessage("config.save.validation_failed")
        elif spec.kind == FieldKind.COLORS and isinstance(location[-1], int):
            friendly_message = IssueMessage("config.validation.color_invalid", index=location[-1] + 1)
        else:
            friendly_message = _model_message(spec, path, error_type)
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
            code = ValidationErrorCode.IDENTIFIER_DUPLICATE
            message = IssueMessage(_ERROR_MESSAGES[code], identifier=identifier)
            issues.extend(ValidationIssue(key, ("identifier",), message, code=code) for key in keys)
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
        except (TypeError, ValueError) as error:
            conversion_failures.add((None, spec.path))
            issues.append(ValidationIssue(None, spec.path, _decode_message(spec, error)))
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
        payload: dict[str, Any] = {}
        for spec in specs:
            raw = _read_user_field(user, spec)
            try:
                value = spec.to_config(raw)
            except PurchaseValueError as error:
                for name in error.fields:
                    message = IssueMessage(
                        "config.validation.integer_required", field=IssueMessage(spec.text_key("label", name))
                    )
                    issues.append(ValidationIssue(user.key, (*spec.path, name), message))
                value = error.decoded
            except (TypeError, ValueError) as error:
                conversion_failures.add((user.key, spec.path))
                issues.append(ValidationIssue(user.key, _editable_path(spec.path), _decode_message(spec, error)))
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
        return matches(issue) or (identifiers and issue.code is ValidationErrorCode.IDENTIFIER_DUPLICATE)

    if tuple(issue for issue in current if affected(issue)) == updated:
        return current
    retained = tuple(issue for issue in current if not affected(issue))
    return retained + updated
