from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

import app.config as config_module
from app.gui.config.fields import FIELD_BY_PATH, GLOBAL_FIELDS, USER_FIELDS, FieldKind, FieldPath, RawValue
from app.gui.config.session import ConfigEditSession
from app.gui.config.validation import validate_session
from app.schemas import PurchaseChargeConfig, PurchaseMaxChargeConfig, WplaceCredentials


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
        "users": list(users),
    }


def test_registry_covers_all_config_leaves_and_choice_labels() -> None:
    paths = [spec.path for spec in (*GLOBAL_FIELDS, *USER_FIELDS)]

    assert len(paths) == len(set(paths))
    assert len(FIELD_BY_PATH) == len(paths)
    assert {spec.kind for spec in USER_FIELDS} == {
        FieldKind.TEXT,
        FieldKind.MULTILINE,
        FieldKind.SOURCE,
        FieldKind.COORDS,
        FieldKind.AREA,
        FieldKind.COLORS,
        FieldKind.ENUM,
        FieldKind.INT,
        FieldKind.OPTIONAL_INT,
        FieldKind.PURCHASE,
    }
    assert all(len(spec.choice_labels) == len(spec.choices) for spec in (*GLOBAL_FIELDS, *USER_FIELDS))
    assert all(spec.persisted for spec in GLOBAL_FIELDS)
    assert not FIELD_BY_PATH[("_template_source",)].persisted


def test_nondefault_paint_mode_and_nested_values_round_trip() -> None:
    result = validate_session(ConfigEditSession(_raw(_user("paint-user"))))

    assert result.success
    assert result.config is not None
    user = result.config.users[0]
    assert user.paint_input_mode == "space_drag_retrace"
    assert user.template.coords.as_tuple() == (1, 2, 3, 4)
    assert user.selected_area == (5, 6, 7, 8)
    assert user.min_paint_charges == 17
    assert user.max_paint_charges == 70
    assert isinstance(user.auto_purchase, PurchaseMaxChargeConfig)
    assert user.auto_purchase.type == "max_charges"
    assert user.auto_purchase.target_max == 450
    assert user.auto_purchase.retain_droplets == 1250
    assert user.credentials.token.get_secret_value() == "cookie-value"
    assert result.config.browser == "firefox"
    assert result.config.proxy == "http://127.0.0.1:8080"


@pytest.mark.parametrize(
    ("missing", "expected"),
    [
        (("identifier",), (("identifier",),)),
        (("template", "coords"), (("template", "coords"),)),
        (("credentials", "token"), (("credentials", "token"),)),
        (("template", "file_id"), (("template", "file_id"),)),
        (("credentials",), (("credentials", "token"),)),
        (("template",), (("template", "file_id"), ("template", "coords"))),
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

    session = ConfigEditSession(_raw(raw_user))
    result = validate_session(session)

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

    result = validate_session(ConfigEditSession(raw))

    assert result.success
    assert result.config == config_module.Config.model_validate(raw)


def test_invalid_coordinates_and_area_survive_user_switching() -> None:
    session = ConfigEditSession(_raw(_user("first"), _user("second")))
    session.set_value("user-1", ("template", "coords"), "not a coordinate")
    session.set_value("user-1", ("selected_area",), "1,2,nope,4")
    session.selected_key = "user-2"

    assert session.selected_key == "user-2"
    assert session.get_user("user-1").fields[("template", "coords")] == "not a coordinate"
    assert session.get_user("user-1").fields[("selected_area",)] == "1,2,nope,4"

    result = validate_session(session)
    assert not result.success
    assert {(issue.user_key, issue.path) for issue in result.issues} >= {
        ("user-1", ("template", "coords")),
        ("user-1", ("selected_area",)),
    }


def test_edit_revert_is_clean_and_snapshot_is_isolated() -> None:
    session = ConfigEditSession(_raw(_user("revert-user")))
    assert not session.has_unsaved_changes()

    session.set_value(None, ("language",), "zh_CN")
    assert session.has_unsaved_changes()
    session.set_value(None, ("language",), "en_US")
    assert not session.has_unsaved_changes()

    session.set_value("user-1", ("credentials", "token"), "edited-token")
    assert session.has_unsaved_changes()
    session.set_value("user-1", ("credentials", "token"), "cookie-value")
    assert not session.has_unsaved_changes()

    snapshot = session.snapshot()
    snapshot.set_value("user-1", ("identifier",), "snapshot-only")
    assert session.get_user("user-1").fields[("identifier",)] == "revert-user"
    assert snapshot.get_user("user-1").key == "user-1"


def test_user_removal_keeps_selection_safe_and_new_keys_stable() -> None:
    session = ConfigEditSession(_raw(_user("one"), _user("two")))
    session.selected_key = "user-2"
    session.remove_user("user-2")

    assert [user.key for user in session.users] == ["user-1"]
    assert session.selected_key == "user-1"
    added = session.add_user()
    assert added.key == "user-3"
    assert session.selected_key == "user-3"
    assert added.fields[("identifier",)] == "user-1"

    session.remove_user("user-1")
    assert session.selected_key == "user-3"
    with pytest.raises(ValueError, match="at least one user must remain"):
        session.remove_user("user-3")


def test_purchase_mode_switch_preserves_inactive_branch_values() -> None:
    session = ConfigEditSession(_raw(_user("purchase-user")))
    purchase_path = ("auto_purchase",)
    purchase = session.get_user("user-1").fields[purchase_path]
    assert isinstance(purchase, dict)
    assert purchase == {"type": "max_charges", "target_max": "450", "retain_droplets": "1250"}

    session.set_value("user-1", purchase_path, {**purchase, "type": "charges"})
    switched = session.get_user("user-1").fields[purchase_path]
    assert isinstance(switched, dict)
    assert switched == {"type": "charges", "target_max": "450", "retain_droplets": "1250"}
    result = validate_session(session)
    assert result.success
    assert result.config is not None
    assert isinstance(result.config.users[0].auto_purchase, PurchaseChargeConfig)
    assert result.config.users[0].auto_purchase.type == "charges"
    assert result.config.users[0].auto_purchase.retain_droplets == 1250

    session.set_value("user-1", purchase_path, {**switched, "type": "max_charges"})
    restored = session.get_user("user-1").fields[purchase_path]
    assert isinstance(restored, dict)
    assert restored["target_max"] == "450"


@pytest.mark.parametrize(
    ("target", "expected"),
    [(None, None), ("", None), (" ", None), ("0", 0), (0, 0), (" 0 ", 0), ("450", 450), (450, 450)],
)
def test_purchase_target_normalization_preserves_raw_draft(target: RawValue, expected: int | None) -> None:
    session = ConfigEditSession(_raw(_user("target-user")))
    purchase: dict[str, RawValue] = {"type": "max_charges", "target_max": target, "retain_droplets": "1250"}
    session.set_value("user-1", ("auto_purchase",), purchase)

    result = validate_session(session)

    assert result.success
    assert result.config is not None
    saved = result.config.users[0].auto_purchase
    assert isinstance(saved, PurchaseMaxChargeConfig)
    assert saved.target_max == expected
    assert saved.retain_droplets == 1250
    assert session.get_user("user-1").fields[("auto_purchase",)] == purchase


@pytest.mark.parametrize(
    ("minimum", "maximum", "expected_fields"),
    [
        (0, 0, {"min_paint_charges", "max_paint_charges"}),
        (0, 10, {"min_paint_charges"}),
        (30, 0, {"max_paint_charges"}),
        (30, 10, {"max_paint_charges"}),
    ],
)
def test_config_charge_constraints_report_field_locations(
    minimum: int, maximum: int, expected_fields: set[str]
) -> None:
    raw_user = _user("charge-user")
    raw_user["min_paint_charges"] = minimum
    raw_user["max_paint_charges"] = maximum

    with pytest.raises(ValidationError) as error:
        config_module.Config.model_validate(_raw(raw_user))

    assert {item["loc"] for item in error.value.errors(include_input=False)} == {
        ("users", 0, field) for field in expected_fields
    }


@pytest.mark.parametrize("target", ["-1", -1, " -5 "])
def test_negative_purchase_target_reports_field_error_without_discarding_draft(target: RawValue) -> None:
    session = ConfigEditSession(_raw(_user("target-user")))
    purchase: dict[str, RawValue] = {"type": "max_charges", "target_max": target, "retain_droplets": "1250"}
    session.set_value("user-1", ("auto_purchase",), purchase)

    result = validate_session(session)

    assert not result.success
    assert result.config is None
    assert [(issue.user_key, issue.path) for issue in result.issues] == [("user-1", ("auto_purchase", "target_max"))]
    assert session.get_user("user-1").fields[("auto_purchase",)] == purchase


@pytest.mark.parametrize("mode", ["max_charges", "charges"])
@pytest.mark.parametrize("retain", ["-1", -1, " -5 "])
def test_negative_retained_droplets_reports_field_error_without_discarding_draft(mode: str, retain: RawValue) -> None:
    session = ConfigEditSession(_raw(_user("purchase-user")))
    purchase: dict[str, RawValue] = {"type": mode, "target_max": "450", "retain_droplets": retain}
    session.set_value("user-1", ("auto_purchase",), purchase)

    result = validate_session(session)

    assert not result.success
    assert result.config is None
    assert [(issue.user_key, issue.path) for issue in result.issues] == [
        ("user-1", ("auto_purchase", "retain_droplets"))
    ]
    assert session.get_user("user-1").fields[("auto_purchase",)] == purchase


@pytest.mark.parametrize(
    ("mode", "field"),
    [("max_charges", "target_max"), ("max_charges", "retain_droplets"), ("charges", "retain_droplets")],
)
def test_config_load_rejects_negative_purchase_parameters(
    mode: str, field: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    purchase: dict[str, RawValue] = {"type": mode, "target_max": 450, "retain_droplets": 0}
    purchase[field] = -1
    raw_user = _user("purchase-user")
    raw_user["auto_purchase"] = purchase
    path = tmp_path / "config.json"
    path.write_text(json.dumps(_raw(raw_user)), encoding="utf-8")
    monkeypatch.setattr(config_module, "CONFIG_FILE", path)
    monkeypatch.setattr(config_module.Config, "_cache", None)

    with pytest.raises(ValidationError) as error:
        config_module.Config.load()

    assert any(
        item["loc"][:3] == ("users", 0, "auto_purchase") and item["loc"][-1] == field
        for item in error.value.errors(include_input=False)
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (("credentials", "token"), ""),
        (("credentials", "token"), " \t "),
        (("template", "file_id"), "../escape"),
        (("template", "file_id"), r"..\escape"),
        (("template", "coords"), {"tlx": 2048, "tly": 0, "pxx": 0, "pxy": 0}),
        (("template", "coords"), {"tlx": 0, "tly": 0, "pxx": 1000, "pxy": 0}),
    ],
)
def test_config_load_rejects_invalid_credentials_and_templates(
    field: tuple[str, str], value: RawValue, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    raw_user = _user("model-user")
    section = raw_user[field[0]]
    assert isinstance(section, dict)
    section[field[1]] = value
    path = tmp_path / "config.json"
    path.write_text(json.dumps(_raw(raw_user)), encoding="utf-8")
    monkeypatch.setattr(config_module, "CONFIG_FILE", path)
    monkeypatch.setattr(config_module.Config, "_cache", None)

    with pytest.raises(ValidationError) as error:
        config_module.Config.load()

    assert any(item["loc"][:4] == ("users", 0, *field) for item in error.value.errors(include_input=False))


@pytest.mark.parametrize("value", ["placeholder-cookie", " placeholder-cookie "])
def test_credentials_preserve_nonblank_cookie_values(value: str) -> None:
    credentials = WplaceCredentials(token=value)

    assert credentials.to_pw_cookies()[0]["value"] == value


@pytest.mark.parametrize(
    ("mode", "target", "retain"),
    [
        ("max_charges", None, 0),
        ("max_charges", 0, 0),
        ("max_charges", 1, 1),
        ("max_charges", 1_000_001, 1_000_000_001),
        ("charges", None, 0),
        ("charges", None, 1_000_000_001),
    ],
)
def test_config_preserves_valid_purchase_parameters(mode: str, target: int | None, retain: int) -> None:
    raw_user = _user("purchase-user")
    raw_user["auto_purchase"] = {"type": mode, "target_max": target, "retain_droplets": retain}

    config = config_module.Config.model_validate_json(json.dumps(_raw(raw_user)))

    purchase = config.users[0].auto_purchase
    assert purchase is not None
    assert purchase.retain_droplets == retain
    if mode == "max_charges":
        assert isinstance(purchase, PurchaseMaxChargeConfig)
        assert purchase.target_max == target
    else:
        assert isinstance(purchase, PurchaseChargeConfig)


@pytest.mark.parametrize("mode", ["none", "charges"])
def test_inactive_purchase_target_does_not_block_saving(mode: str) -> None:
    session = ConfigEditSession(_raw(_user("target-user")))
    purchase: dict[str, RawValue] = {"type": mode, "target_max": "-1", "retain_droplets": "1250"}
    session.set_value("user-1", ("auto_purchase",), purchase)

    result = validate_session(session)

    assert result.success
    assert result.config is not None
    saved = result.config.users[0].auto_purchase
    if mode == "none":
        assert saved is None
    else:
        assert isinstance(saved, PurchaseChargeConfig)
        assert saved.retain_droplets == 1250
    assert session.get_user("user-1").fields[("auto_purchase",)] == purchase


def test_unknown_loaded_enum_is_preserved_and_reported() -> None:
    raw_user = _user("enum-user")
    raw_user["paint_input_mode"] = "future_input_mode"
    session = ConfigEditSession(_raw(raw_user))

    assert session.get_user("user-1").fields[("paint_input_mode",)] == "future_input_mode"
    result = validate_session(session)

    assert not result.success
    assert any(issue.user_key == "user-1" and issue.path == ("paint_input_mode",) for issue in result.issues)
    assert session.get_user("user-1").fields[("paint_input_mode",)] == "future_input_mode"


def test_empty_token_is_rejected_without_token_content_in_issues() -> None:
    raw_user = _user("token-user", token="")
    session = ConfigEditSession(_raw(raw_user))
    result = validate_session(session)

    assert not result.success
    assert [(issue.user_key, issue.path) for issue in result.issues] == [("user-1", ("credentials", "token"))]
    assert all("cookie-value" not in issue.message for issue in result.issues)
    assert all("clearance-value" not in issue.message for issue in result.issues)


def test_invalid_token_payload_is_not_echoed() -> None:
    raw_user = _user("token-user")
    credentials = raw_user["credentials"]
    assert isinstance(credentials, dict)
    credentials["token"] = {"value": "private-token-value"}
    session = ConfigEditSession(_raw(raw_user))
    result = validate_session(session)

    assert not result.success
    assert any(issue.path == ("credentials", "token") for issue in result.issues)
    assert all("private-token-value" not in issue.message for issue in result.issues)


def test_duplicate_identifiers_report_each_stable_user_key() -> None:
    session = ConfigEditSession(_raw(_user("duplicate"), _user(" duplicate ")))

    result = validate_session(session)

    assert not result.success
    duplicate_issues = [issue for issue in result.issues if issue.path == ("identifier",)]
    assert {issue.user_key for issue in duplicate_issues} == {"user-1", "user-2"}
    assert all("duplicate" in issue.message.lower() for issue in duplicate_issues)


def test_first_run_defaults_and_accept_saved_clear_template_sources() -> None:
    session = ConfigEditSession()
    assert [user.key for user in session.users] == ["user-1"]
    assert session.selected_key == "user-1"
    assert not session.has_unsaved_changes()
    assert session.users[0].fields[("identifier",)] == "user-1"
    assert session.users[0].fields[("template", "coords")] == "(Tl X: 0, Tl Y: 0, Px X: 0, Px Y: 0)"

    session.set_value("user-1", ("_template_source",), "C:/images/template.png")
    snapshot = session.snapshot()
    snapshot.accept_saved()
    assert snapshot.get_user("user-1").fields[("_template_source",)] == ""
    assert session.get_user("user-1").fields[("_template_source",)] == "C:/images/template.png"

    session.accept_saved()
    assert session.get_user("user-1").fields[("_template_source",)] == ""
    assert not session.has_unsaved_changes()
