import json
from typing import LiteralString

import pytest
from pydantic import ValidationError

import app.config as config_module
from app import const
from app.gui.config.fields import GLOBAL_FIELD_BY_PATH, USER_FIELD_BY_PATH
from app.gui.config.sections import Section
from app.gui.config.session import ConfigEditSession
from app.gui.config.validation import area_error_message, validate_field, validate_globals, validate_users
from app.i18n import Lang, LanguageCode, lang, tr
from app.schemas import PaintInputMode, PurchaseChargeConfig, PurchaseMaxChargeConfig, WplaceCredentials
from app.schemas.errors import ValidationErrorCode
from app.schemas.fields import FieldPath, RawValue


def _user(identifier: str, *, token: str = "cookie-value") -> dict[str, RawValue]:  # noqa: S107
    return {
        "identifier": identifier,
        "credentials": {"token": token, "cf_clearance": "clearance-value"},
        "template": {
            "file_id": f"template-{identifier}",
            "coords": {"tlx": 1, "tly": 2, "pxx": 3, "pxy": 4},
        },
        "preferred_colors": [],
        "selected_area": [5, 6, 7, 8],
        "auto_purchase": {
            "type": "max_charges",
            "target_max": 450,
            "retain_droplets": 1250,
        },
        "paint_input_mode": "space_drag_retrace",
        "min_paint_charges": 17,
        "max_paint_charges": 70,
    }


def _raw(*users: dict[str, RawValue]) -> dict[str, RawValue]:
    return {
        "browser": "firefox",
        "proxy": "http://127.0.0.1:8080",
        "log_level": "INFO",
        "check_update": False,
        "disable_notifications": True,
        "language": "en_US",
        "theme": "dark",
        "users": list(users),
    }


def _session(raw: dict[str, RawValue]) -> ConfigEditSession:
    session = ConfigEditSession()
    session.replace_globals(raw)
    session.replace_users(raw)
    return session


def test_legacy_choice_values_round_trip_through_typed_models() -> None:
    user = _user("legacy")
    raw = _raw(user)
    session = _session(raw)
    settings = validate_globals(session).config
    users = validate_users(session).config
    assert settings is not None
    assert users is not None
    assert settings.browser is config_module.BrowserType.FIREFOX
    assert settings.log_level is config_module.LogLevel.INFO
    assert settings.language is LanguageCode.EN_US
    assert settings.theme is config_module.ThemeMode.DARK
    assert users.users[0].paint_input_mode is PaintInputMode.SPACE_DRAG_RETRACE
    assert json.loads(settings.model_dump_json()) == {k: v for k, v in raw.items() if k != "users"}
    assert json.loads(users.model_dump_json())["users"][0]["paint_input_mode"] == user["paint_input_mode"]
    assert not session.has_unsaved_changes()


@pytest.mark.usefixtures("_isolated_config")
def test_incomplete_draft_keeps_file_id_without_inventing_an_alias() -> None:
    path = const.USERS_CONFIG_FILE
    contents = json.dumps({"users": [{"template": {"file_id": "legacy"}}]})
    path.write_text(contents, encoding="utf-8")
    draft = ConfigEditSession()
    draft.replace_users(config_module.read_users_document())
    assert draft.users[0].fields[("template", "file_id")] == "legacy"
    assert draft.users[0].fields[("template", "alias")] == ""
    assert path.read_text(encoding="utf-8") == contents


@pytest.mark.parametrize(("value", "expected"), [("  ", None), ("  a/b  ", "a/b")])
def test_alias_is_display_only(value: str, expected: str | None) -> None:
    session = _session(_raw(_user("old")))
    session.set_value("user-1", ("template", "alias"), value)
    result = validate_users(session)
    assert result.config is not None
    template = result.config.users[0].template
    assert template.alias == expected
    assert template.file.name == "template-old.png"


@pytest.mark.parametrize(
    ("user_key", "path"),
    [(None, ("proxy",)), ("user-1", ("credentials", "cf_clearance"))],
)
@pytest.mark.parametrize(("raw", "expected"), [(None, None), ("", None), ("   ", None), ("  edited  ", "edited")])
def test_nullable_text_drafts_validate_without_changing_raw_values(
    user_key: str | None, path: FieldPath, raw: RawValue, expected: str | None
) -> None:
    session = _session(_raw(_user("nullable-user")))
    session.set_value(user_key, path, raw)

    if user_key is None:
        settings = validate_globals(session).config
        assert settings is not None
        assert settings.proxy == expected
        assert session.globals[path] == raw
    else:
        users = validate_users(session).config
        assert users is not None
        saved = users.users[0].credentials.cf_clearance
        assert (saved.get_secret_value() if saved is not None else None) == expected
        assert session.get_user(user_key).fields[path] == raw


@pytest.mark.parametrize(
    ("missing", "expected"),
    [
        (("identifier",), (("identifier",),)),
        (("template", "coords"), (("template", "coords"),)),
        (("credentials", "token"), (("credentials", "token"),)),
        (("template", "file_id"), (("_template_source",),)),
        (("credentials",), (("credentials", "token"),)),
        (("template",), (("_template_source",), ("template", "coords"))),
    ],
)
def test_loaded_user_missing_required_fields_remains_invalid(
    missing: FieldPath, expected: tuple[FieldPath, ...]
) -> None:
    raw_user = _user("existing-user")
    parent = raw_user
    for part in missing[:-1]:
        child = parent[part]
        assert isinstance(child, dict)
        parent = child
    del parent[missing[-1]]

    session = _session(_raw(raw_user))
    result = validate_users(session)

    assert not result.success
    assert result.config is None
    assert {issue.path for issue in result.issues} == set(expected)
    assert all(session.users[0].fields[path] == "" for path in expected)
    assert not session.has_unsaved_changes()


def test_loaded_user_missing_optional_fields_uses_model_defaults() -> None:
    raw_user: dict[str, RawValue] = {
        "identifier": "existing-user",
        "credentials": {"token": "cookie-value"},
        "template": {"file_id": "template", "coords": {"tlx": 1, "tly": 2, "pxx": 3, "pxy": 4}},
    }
    raw = _raw(raw_user)

    result = validate_users(_session(raw))

    assert result.success
    assert result.config == config_module.UsersConfig.model_validate(raw)


@pytest.mark.parametrize(
    ("coords", "expected"),
    [
        ({"tlx": "1", "tly": "2", "pxx": "3", "pxy": "4"}, "(Tl X: 1, Tl Y: 2, Px X: 3, Px Y: 4)"),
        ({"tlx": 1, "tly": 2, "pxx": 3}, {"tlx": 1, "tly": 2, "pxx": 3}),
        (
            {"tlx": 1, "tly": 2, "pxx": "invalid", "pxy": 4},
            {"tlx": 1, "tly": 2, "pxx": "invalid", "pxy": 4},
        ),
    ],
)
def test_loaded_coordinates_preserve_invalid_drafts(coords: RawValue, expected: RawValue) -> None:
    raw_user = _user("coordinate-user")
    template = raw_user["template"]
    assert isinstance(template, dict)
    template["coords"] = coords

    session = _session(_raw(raw_user))

    assert session.get_user("user-1").fields[("template", "coords")] == expected
    assert not session.has_unsaved_changes()


def test_invalid_coordinates_and_area_survive_user_switching() -> None:
    session = _session(_raw(_user("first"), _user("second")))
    session.set_value("user-1", ("template", "coords"), "not a coordinate")
    session.set_value("user-1", ("selected_area",), "1,2,nope,4")
    session.selected_key = "user-2"

    assert session.get_user("user-1").fields[("template", "coords")] == "not a coordinate"
    assert session.get_user("user-1").fields[("selected_area",)] == "1,2,nope,4"

    result = validate_users(session)
    assert not result.success
    assert {(issue.user_key, issue.path) for issue in result.issues} >= {
        ("user-1", ("template", "coords")),
        ("user-1", ("selected_area",)),
    }


def test_session_snapshot_is_isolated_from_edits() -> None:
    session = _session(_raw(_user("snapshot-user")))
    snapshot = session.snapshot((Section.USERS,))
    snapshot.users[0].fields[("identifier",)] = "snapshot-only"

    assert session.get_user("user-1").fields[("identifier",)] == "snapshot-user"
    assert not session.has_unsaved_changes()
    assert snapshot.users[0].fields != session.users[0].fields


def test_scoped_snapshots_exclude_unrelated_drafts() -> None:
    session = _session(_raw(_user("existing")))
    settings = session.snapshot((Section.GLOBAL,))
    assert settings.globals == session.globals
    assert not settings.users
    users = session.snapshot((Section.USERS,))
    assert not users.globals
    assert users.users == session.users
    users.users[0].fields[("credentials", "token")] = "refreshed"
    assert session.users[0].fields[("credentials", "token")] == "cookie-value"


def test_user_removal_keeps_selection_safe_and_new_keys_stable() -> None:
    session = _session(_raw(_user("one"), _user("two")))
    first, removed = (user.key for user in session.users)
    session.selected_key = removed
    session.remove_user(removed)

    assert [user.key for user in session.users] == [first]
    assert session.selected_key == first
    added = session.add_user()
    assert added.key not in {first, removed}
    assert session.selected_key == added.key

    session.remove_user(first)
    assert session.selected_key == added.key
    session.remove_user(added.key)
    assert session.selected_key is None
    assert validate_users(session).success


@pytest.mark.parametrize(
    ("target", "expected"),
    [("", None), ("0", 0), ("450", 450)],
)
def test_purchase_target_normalization_preserves_raw_draft(target: RawValue, expected: int | None) -> None:
    session = _session(_raw(_user("target-user")))
    purchase: dict[str, RawValue] = {"type": "max_charges", "target_max": target, "retain_droplets": "1250"}
    session.set_value("user-1", ("auto_purchase",), purchase)

    result = validate_users(session)

    assert result.success
    assert result.config is not None
    saved = result.config.users[0].auto_purchase
    assert isinstance(saved, PurchaseMaxChargeConfig)
    assert saved.target_max == expected
    assert saved.retain_droplets == 1250
    assert session.get_user("user-1").fields[("auto_purchase",)] == purchase


def test_negative_purchase_target_reports_field_error_without_discarding_draft() -> None:
    session = _session(_raw(_user("target-user")))
    purchase: dict[str, RawValue] = {"type": "max_charges", "target_max": "-1", "retain_droplets": "1250"}
    session.set_value("user-1", ("auto_purchase",), purchase)

    result = validate_users(session)

    assert not result.success
    assert result.config is None
    assert [(issue.user_key, issue.path) for issue in result.issues] == [("user-1", ("auto_purchase", "target_max"))]
    assert session.get_user("user-1").fields[("auto_purchase",)] == purchase


@pytest.mark.parametrize("mode", ["max_charges", "charges"])
def test_negative_retained_droplets_reports_field_error_without_discarding_draft(mode: str) -> None:
    session = _session(_raw(_user("purchase-user")))
    purchase: dict[str, RawValue] = {"type": mode, "target_max": "450", "retain_droplets": "-1"}
    session.set_value("user-1", ("auto_purchase",), purchase)

    result = validate_users(session)

    assert not result.success
    assert result.config is None
    assert [(issue.user_key, issue.path) for issue in result.issues] == [
        ("user-1", ("auto_purchase", "retain_droplets"))
    ]
    assert session.get_user("user-1").fields[("auto_purchase",)] == purchase


@pytest.mark.parametrize("value", ["placeholder-cookie", " placeholder-cookie "])
def test_credentials_preserve_nonblank_cookie_values(value: str) -> None:
    credentials = WplaceCredentials(token=value)

    assert credentials.to_pw_cookies()[0]["value"] == value


@pytest.mark.parametrize("mode", ["none", "charges"])
def test_inactive_purchase_target_does_not_block_saving(mode: str) -> None:
    session = _session(_raw(_user("target-user")))
    purchase: dict[str, RawValue] = {"type": mode, "target_max": "-1", "retain_droplets": "1250"}
    session.set_value("user-1", ("auto_purchase",), purchase)

    result = validate_users(session)

    assert result.success
    assert result.config is not None
    saved = result.config.users[0].auto_purchase
    if mode == "none":
        assert saved is None
    else:
        assert isinstance(saved, PurchaseChargeConfig)
        assert saved.retain_droplets == 1250
    assert session.get_user("user-1").fields[("auto_purchase",)] == purchase


def test_existing_issue_retranslates_field_label_without_revalidation(isolated_lang: Lang) -> None:
    isolated_lang.set_language("zh_CN")
    session = _session({"browser": "other"})
    (issue,) = validate_globals(session).issues
    original = issue.message
    label_key = GLOBAL_FIELD_BY_PATH[("browser",)].text_key("label")
    assert original == tr("config.validation.unknown_choice", field=tr(label_key))

    isolated_lang.set_language("en_US")
    assert issue.message != original
    assert issue.message == tr("config.validation.unknown_choice", field=tr(label_key))


def test_empty_token_is_rejected_without_token_content_in_issues() -> None:
    raw_user = _user("token-user", token="")
    session = _session(_raw(raw_user))
    result = validate_users(session)

    assert not result.success
    assert [(issue.user_key, issue.path) for issue in result.issues] == [("user-1", ("credentials", "token"))]
    assert all("clearance-value" not in issue.message for issue in result.issues)


@pytest.mark.parametrize("language", lang.supported_languages)
@pytest.mark.parametrize(
    ("path", "value", "message_key"),
    [
        (("browser",), "other", "config.validation.unknown_choice"),
        (("language",), "other", "config.validation.unknown_choice"),
        (("theme",), "other", "config.validation.unknown_choice"),
        (("log_level",), "other", "config.validation.unknown_choice"),
        (("check_update",), 0, "config.validation.boolean_required"),
        (("disable_notifications",), "false", "config.validation.boolean_required"),
        (("paint_input_mode",), "other", "config.validation.unknown_choice"),
        (("min_paint_charges",), "invalid", "config.validation.integer_required"),
        (("max_paint_charges",), "invalid", "config.validation.integer_required"),
        (("auto_purchase",), {"type": "other"}, "config.validation.unknown_choice"),
        (("credentials", "token"), {"value": "private-value"}, "config.validation.text_required"),
        (("credentials", "cf_clearance"), ["private-value"], "config.validation.optional_text"),
        (("template", "alias"), 42, "config.validation.optional_text"),
        (("template", "coords"), "", ValidationErrorCode.COORDS_EMPTY.tr_key()),
        (("template", "coords"), "  ", ValidationErrorCode.COORDS_EMPTY.tr_key()),
        (("template", "coords"), "1,2", ValidationErrorCode.COORDS_FORMAT.tr_key()),
        (("template", "coords"), "0,-1,0,0", ValidationErrorCode.COORDS_TILE.tr_key()),
        (("template", "coords"), "0,0,0,1000", ValidationErrorCode.COORDS_PIXEL.tr_key()),
        (("selected_area",), "1,2,", "config.validation.selected_area_format"),
        (("selected_area",), "-1,2,3,4", ValidationErrorCode.SELECTED_AREA_ORIGIN.tr_key()),
        (("selected_area",), "0,0,4,0", ValidationErrorCode.SELECTED_AREA_SIZE.tr_key()),
        (("preferred_colors",), "other", "config.validation.colors_list"),
    ],
)
def test_loaded_and_blurred_field_feedback(
    isolated_lang: Lang, language: str, path: FieldPath, value: RawValue, message_key: LiteralString
) -> None:
    isolated_lang.set_language(language)
    if path in GLOBAL_FIELD_BY_PATH:
        spec = GLOBAL_FIELD_BY_PATH[path]
        key = None
        raw: dict[str, RawValue] = {path[0]: value}
    else:
        spec = USER_FIELD_BY_PATH[path]
        key = "user-1"
        user = _user("sample")
        if len(path) == 1:
            user[path[0]] = value
        else:
            parent = user[path[0]]
            assert isinstance(parent, dict)
            parent[path[1]] = value
        raw = _raw(user)
    session = _session(raw)
    issues = validate_globals(session).issues if key is None else validate_users(session).issues
    (issue,) = issues
    assert issue.path == path
    assert issue.message == tr(message_key, field=tr(spec.text_key("label")))
    assert issue.message != message_key
    assert "private-value" not in issue.message
    assert validate_field(session, key, path, ()) == issues
    assert not session.has_unsaved_changes()


@pytest.mark.parametrize("language", lang.supported_languages)
def test_bad_colors_report_one_based_positions(isolated_lang: Lang, language: str) -> None:
    isolated_lang.set_language(language)
    user = _user("sample")
    path: FieldPath = ("preferred_colors",)
    user["preferred_colors"] = [USER_FIELD_BY_PATH[path].choices[0], "unknown-color", 42]
    session = _session(_raw(user))
    issues = validate_users(session).issues
    assert [(issue.path, issue.message) for issue in issues] == [
        (path, tr("config.validation.color_invalid", index=index)) for index in (2, 3)
    ]
    assert validate_field(session, "user-1", path, ()) == issues


def test_invalid_token_payload_is_not_echoed() -> None:
    raw_user = _user("token-user")
    credentials = raw_user["credentials"]
    assert isinstance(credentials, dict)
    credentials["token"] = {"value": "private-token-value"}
    session = _session(_raw(raw_user))
    result = validate_users(session)

    assert not result.success
    assert any(issue.path == ("credentials", "token") for issue in result.issues)
    assert all("private-token-value" not in issue.message for issue in result.issues)


def test_duplicate_error_only_exposes_public_names() -> None:
    raw = _raw(_user("second"), _user("first"), _user("second"), _user("first"))
    with pytest.raises(ValidationError) as error:
        config_module.UsersConfig.model_validate(raw)
    (detail,) = error.value.errors(include_input=False)
    assert detail["type"] == ValidationErrorCode.IDENTIFIER_DUPLICATE
    assert detail.get("ctx") == {"names": "first, second"}
    assert "first, second" in detail["msg"]
    for secret in ("cookie-value", "clearance-value"):
        assert secret not in str(error.value)
        assert secret not in str(detail)


def test_unknown_area_error_has_localized_fallback() -> None:
    assert area_error_message("unknown_error").resolve() == tr("config.validation.selected_area_format")


def test_duplicate_identifiers_report_each_stable_user_key() -> None:
    session = _session(_raw(_user("duplicate"), _user(" duplicate ")))

    result = validate_users(session)

    assert not result.success
    duplicate_issues = [issue for issue in result.issues if issue.path == ("identifier",)]
    assert {issue.user_key for issue in duplicate_issues} == {"user-1", "user-2"}
    assert all("duplicate" in issue.message.lower() for issue in duplicate_issues)


def test_loaded_config_cannot_request_template_import() -> None:
    user = _user("existing")
    user["_template_source"] = "unexpected.png"
    session = _session(_raw(user))
    assert session.snapshot((Section.USERS,)).users[0].fields[("_template_source",)] == ""
    assert not session.has_unsaved_changes()


@pytest.mark.parametrize("language", lang.supported_languages)
@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("https://127.0.0.1:10809", ValidationErrorCode.PROXY_HTTPS),
        ("socks4://localhost:1080", ValidationErrorCode.PROXY_SCHEME),
        ("http://:8080", ValidationErrorCode.PROXY_HOST),
        ("localhost:0", ValidationErrorCode.PROXY_PORT),
        ("localhost:99999", ValidationErrorCode.PROXY_PORT),
        ("http://private-user:private-password@localhost:abc", ValidationErrorCode.PROXY_PORT),
        ("http://localhost/path", ValidationErrorCode.PROXY_COMPONENTS),
        ("http://localhost?x=1", ValidationErrorCode.PROXY_COMPONENTS),
        ("http://localhost#fragment", ValidationErrorCode.PROXY_COMPONENTS),
        ("http://local host:8080", ValidationErrorCode.PROXY_CHARACTERS),
        ("http://local\x7fhost", ValidationErrorCode.PROXY_CHARACTERS),
        ("http://[invalid", ValidationErrorCode.PROXY_FORMAT),
    ],
)
def test_proxy_error_is_actionable_and_redacted(
    isolated_lang: Lang, language: str, value: str, code: ValidationErrorCode
) -> None:
    isolated_lang.set_language(language)
    session = _session({"proxy": value})
    (issue,) = validate_globals(session).issues
    assert issue.path == ("proxy",)
    key = code.tr_key()
    assert issue.message == tr(key)
    assert issue.message != key
    with pytest.raises(ValidationError, match="invalid proxy URL") as error:
        config_module.GlobalConfig(proxy=value)
    (detail,) = error.value.errors(include_input=False)
    assert detail["type"] == code.value
    assert not detail.get("ctx")
    for text in (issue.message, str(error.value), str(detail)):
        assert "private-user" not in text
        assert "private-password" not in text


@pytest.mark.parametrize(("number", "flag"), [(1, True), (0, False)])
def test_correcting_numeric_boolean_requires_save(number: int, flag: bool) -> None:
    raw = _raw(_user("existing"))
    raw["check_update"] = number
    session = _session(raw)
    assert not validate_globals(session).success
    session.set_value(None, ("check_update",), flag)
    assert validate_globals(session).success
    assert session.has_unsaved_changes()
    session.set_value(None, ("check_update",), number)
    assert not session.has_unsaved_changes()


def test_integral_area_numbers_round_trip_without_truncating_fractions() -> None:
    user = _user("existing")
    user["selected_area"] = [1.0, 2.0, 3.0, 4.0]
    session = _session(_raw(user))
    config = validate_users(session).config
    assert config is not None
    assert config.users[0].selected_area == (1, 2, 3, 4)
    assert not session.has_unsaved_changes()
    user["selected_area"] = [1.5, 2, 3, 4]
    result = validate_users(_session(_raw(user)))
    assert [issue.path for issue in result.issues] == [("selected_area",)]


@pytest.mark.parametrize(("maximum", "invalid"), [("10", False), ("0", True)])
def test_invalid_minimum_skips_only_charge_comparison(maximum: str, invalid: bool) -> None:
    session = _session(_raw(_user("existing")))
    session.set_value("user-1", ("min_paint_charges",), "abc")
    session.set_value("user-1", ("max_paint_charges",), maximum)
    expected = [("min_paint_charges",)]
    if invalid:
        expected.append(("max_paint_charges",))
    assert [issue.path for issue in validate_users(session).issues] == expected
