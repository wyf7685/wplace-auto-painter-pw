import json
from pathlib import Path
from uuid import uuid4

import pytest

import app.config.model as config_module
from app import const
from app.config import UsersConfig
from app.gui.config.persistence import SaveRequest, save_session
from app.gui.config.sections import Section
from app.gui.config.session import ConfigEditSession
from app.gui.config.validation import validate_users
from app.schemas import WplaceCredentials
from app.schemas.user import CREDENTIALS_STORAGE_CONTEXT
from tests.config.persistence.helpers import make_png, make_session, save_all


def test_partial_save_retries_only_settings(template_dir: Path) -> None:
    session = make_session(file_id="image")
    image = template_dir / "image.png"
    image.write_bytes(make_png())
    session.set_value(None, ("language",), "en_US")
    request = SaveRequest.resolve(session, "all", runtime_active=False)
    snapshot = session.snapshot(request.check)
    const.GLOBAL_CONFIG_FILE.mkdir()
    result = save_session(snapshot, request=request)
    assert not result.success
    assert result.saved_scopes == {Section.USERS}
    session.accept_saved_users(snapshot)
    assert session.has_global_changes()
    assert not session.has_users_changes()
    image.unlink()
    const.GLOBAL_CONFIG_FILE.rmdir()
    assert save_all(session).saved_scopes == {Section.GLOBAL}
    assert json.loads(const.GLOBAL_CONFIG_FILE.read_bytes())["language"] == "en_US"


@pytest.mark.usefixtures("_isolated_config")
@pytest.mark.parametrize("clearance", [None, " clearance-value "])
def test_only_storage_dumps_reveal_credentials(clearance: str | None) -> None:
    config = validate_users(make_session(file_id=str(uuid4()))).config
    assert config is not None
    raw = {"token": " cookie-value ", "cf_clearance": clearance}
    credentials = WplaceCredentials.model_validate(raw)
    config.users[0].credentials = credentials
    config.save()

    saved = const.USERS_CONFIG_FILE.read_bytes()
    assert json.loads(saved)["users"][0]["credentials"] == raw
    assert UsersConfig.model_validate_json(saved).users[0].credentials == credentials
    masked = {"token": "**********", "cf_clearance": None if clearance is None else "**********"}
    for context in (None, {"unrelated": True}):
        assert credentials.model_dump(context=context) == masked
        assert json.loads(credentials.model_dump_json(context=context)) == masked
        assert config.model_dump(context=context)["users"][0]["credentials"] == masked
        assert json.loads(config.model_dump_json(context=context))["users"][0]["credentials"] == masked


def test_runtime_save_uses_refreshed_credentials_until_stopped(template_dir: Path) -> None:
    (template_dir / "image.png").write_bytes(make_png())
    assert save_all(make_session(file_id="image")).success
    session = ConfigEditSession()
    session.replace_users(json.loads(const.USERS_CONFIG_FILE.read_bytes()))
    expected = UsersConfig.load().users[0].credentials
    updated = WplaceCredentials.model_validate({"token": "refreshed"})
    assert UsersConfig.update_credentials("persist-user", updated, expected=expected)
    assert not UsersConfig.update_credentials("persist-user", expected, expected=expected)
    session.set_value("user-1", ("min_paint_charges",), "45")
    request = SaveRequest.resolve(session, Section.USERS, runtime_active=True)
    result = save_session(session.snapshot(request.check), request=request)
    assert result.success
    assert UsersConfig.load().users[0].credentials == updated
    assert UsersConfig.load().users[0].min_paint_charges == 45
    session.set_value("user-1", ("identifier",), "renamed")
    session.set_value("user-1", ("credentials", "token"), "manual")
    assert save_all(session).success
    assert UsersConfig.load().users[0].credentials.token.get_secret_value() == "manual"
    assert not UsersConfig.update_credentials("persist-user", expected, expected=updated)


@pytest.mark.usefixtures("_isolated_config")
def test_refresh_preserves_unknown_fields_and_only_publishes_successful_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    users = const.USERS_CONFIG_FILE
    config = validate_users(make_session(file_id=str(uuid4()))).config
    assert config is not None
    document = config.model_dump(context=CREDENTIALS_STORAGE_CONTEXT)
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
