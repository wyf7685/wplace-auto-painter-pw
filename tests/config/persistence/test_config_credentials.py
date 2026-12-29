import json
from pathlib import Path
from uuid import uuid4

import pytest

import app.config.model as config_module
from app.config import UsersConfig
from app.gui.config.persistence import SaveRequest, save_session
from app.gui.config.sections import Section
from app.gui.config.session import ConfigEditSession
from app.gui.config.validation import validate_users
from app.schemas import WplaceCredentials
from tests.config.persistence.helpers import make_png, make_session, save_all


def test_partial_save_retries_only_settings(tmp_path: Path) -> None:
    users = tmp_path / "users.json"
    session = make_session(file_id="image")
    (tmp_path / "image.png").write_bytes(make_png())
    session.set_value(None, ("language",), "en_US")
    snapshot = session.snapshot()
    result = save_session(
        snapshot,
        request=SaveRequest.resolve(session, "all"),
        global_file=tmp_path / "absent" / "global.json",
        users_file=users,
        templates_dir=tmp_path,
    )
    assert not result.success
    assert result.saved_scopes == {Section.USERS}
    session.accept_saved_users(snapshot)
    assert session.has_global_changes()
    assert not session.has_users_changes()
    (tmp_path / "image.png").unlink()
    assert save_all(session, users, tmp_path).saved_scopes == {Section.GLOBAL}
    assert json.loads((tmp_path / "global.json").read_bytes())["language"] == "en_US"


@pytest.mark.parametrize("clearance", [None, " clearance-value "])
def test_only_storage_dumps_reveal_credentials(tmp_path: Path, clearance: str | None) -> None:
    config = validate_users(make_session(file_id=str(uuid4()))).config
    assert config is not None
    raw = {"token": " cookie-value ", "cf_clearance": clearance}
    credentials = WplaceCredentials.model_validate(raw)
    config.users[0].credentials = credentials
    path = tmp_path / "users.json"
    config.save(path=path)

    saved = path.read_bytes()
    assert json.loads(saved)["users"][0]["credentials"] == raw
    assert UsersConfig.model_validate_json(saved).users[0].credentials == credentials
    masked = {"token": "**********", "cf_clearance": None if clearance is None else "**********"}
    for context in (None, {"unrelated": True}):
        assert credentials.model_dump(context=context) == masked
        assert json.loads(credentials.model_dump_json(context=context)) == masked
        assert config.model_dump(context=context)["users"][0]["credentials"] == masked
        assert json.loads(config.model_dump_json(context=context))["users"][0]["credentials"] == masked


def test_runtime_save_uses_refreshed_credentials_until_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    users = tmp_path / "users.json"
    monkeypatch.setattr(config_module, "USERS_CONFIG_FILE", users)
    (tmp_path / "image.png").write_bytes(make_png())
    assert save_all(make_session(file_id="image"), users, tmp_path).success
    session = ConfigEditSession(json.loads(users.read_bytes()))
    expected = UsersConfig.load().users[0].credentials
    updated = WplaceCredentials.model_validate({"token": "refreshed"})
    assert UsersConfig.update_credentials("persist-user", updated, expected=expected)
    assert not UsersConfig.update_credentials("persist-user", expected, expected=expected)
    session.set_value("user-1", ("min_paint_charges",), "45")
    result = save_session(
        session.snapshot(),
        global_file=tmp_path / "global.json",
        users_file=users,
        templates_dir=tmp_path,
        request=SaveRequest.resolve(session, Section.USERS, runtime_active=True),
    )
    assert result.success
    assert UsersConfig.load().users[0].credentials == updated
    assert UsersConfig.load().users[0].min_paint_charges == 45
    session.set_value("user-1", ("identifier",), "renamed")
    session.set_value("user-1", ("credentials", "token"), "manual")
    assert save_all(session, users, tmp_path).success
    assert UsersConfig.load().users[0].credentials.token.get_secret_value() == "manual"
    assert not UsersConfig.update_credentials("persist-user", expected, expected=updated)


def test_refresh_preserves_unknown_fields_and_only_publishes_successful_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = tmp_path / "users.json"
    monkeypatch.setattr(config_module, "USERS_CONFIG_FILE", users)
    monkeypatch.setattr(config_module, "TEMPLATES_DIR", tmp_path)
    config = validate_users(make_session(file_id=str(uuid4()))).config
    assert config is not None
    config.save(path=tmp_path / "seed.json")
    document = json.loads((tmp_path / "seed.json").read_bytes())
    document["users"][0]["credentials"]["extension"] = 42
    other = document["users"][0] | {"identifier": "other", "credentials": {"token": "other-token"}}
    document["users"].append(other)
    users.write_text(json.dumps(document), encoding="utf-8")
    original = UsersConfig.load().users[0].credentials
    refreshed = {"token": "updated", "cf_clearance": "updated-clearance"}
    updated = WplaceCredentials.model_validate(refreshed)

    def fail_write(*_args: object) -> None:
        raise PermissionError("locked")

    with monkeypatch.context() as scoped:
        scoped.setattr(config_module, "write_document", fail_write)
        with pytest.raises(PermissionError, match="locked"):
            UsersConfig.update_credentials("persist-user", updated, expected=original)
    assert UsersConfig.load().users[0].credentials == original
    assert json.loads(users.read_bytes()) == document
    assert updated.model_dump() == {"token": "**********", "cf_clearance": "**********"}
    assert UsersConfig.update_credentials("persist-user", updated, expected=original)
    saved, unchanged = json.loads(users.read_bytes())["users"]
    assert saved["credentials"] == refreshed | {"extension": 42}
    assert unchanged == other
