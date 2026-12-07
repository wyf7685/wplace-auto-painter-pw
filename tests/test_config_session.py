from __future__ import annotations

import pytest

from app.gui.config.fields import FIELD_BY_PATH, GLOBAL_FIELDS, USER_FIELDS, FieldKind, RawValue
from app.gui.config.session import ConfigEditSession
from app.gui.config.validation import validate_session
from app.schemas import PurchaseChargeConfig, PurchaseMaxChargeConfig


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
    token_issues = [
        issue for issue in result.issues if issue.user_key == "user-1" and issue.path == ("credentials", "token")
    ]
    assert token_issues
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

    session.set_value("user-1", ("_template_source",), "C:/images/template.png")
    snapshot = session.snapshot()
    snapshot.accept_saved()
    assert snapshot.get_user("user-1").fields[("_template_source",)] == ""
    assert session.get_user("user-1").fields[("_template_source",)] == "C:/images/template.png"

    session.accept_saved()
    assert session.get_user("user-1").fields[("_template_source",)] == ""
    assert not session.has_unsaved_changes()
