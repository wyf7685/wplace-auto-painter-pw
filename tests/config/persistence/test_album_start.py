import json
from pathlib import Path
from uuid import UUID

import pytest

from app.config import UsersConfig
from app.gui.config.persistence import SaveRequest, save_session
from app.gui.config.sections import Section
from app.gui.config.session import ConfigEditSession
from app.i18n import tr
from app.schemas.fields import RawValue
from tests.config.persistence.helpers import make_png, make_session


def _raw_user(
    identifier: str,
    *,
    file_id: str,
    token: str = "redacted-test-token",  # noqa: S107
    selected_area: list[RawValue] | None = None,
) -> dict[str, RawValue]:
    raw: dict[str, RawValue] = {
        "identifier": identifier,
        "credentials": {"token": token},
        "template": {
            "file_id": file_id,
            "coords": {"tlx": 1, "tly": 2, "pxx": 3, "pxy": 4},
        },
        "preferred_colors": [],
        "selected_area": selected_area,
        "auto_purchase": None,
        "paint_input_mode": "click",
        "min_paint_charges": 30,
        "max_paint_charges": None,
    }
    return raw


def _session(*users: dict[str, RawValue], global_settings: dict[str, RawValue] | None = None) -> ConfigEditSession:
    raw: dict[str, RawValue] = {"users": list(users)}
    if global_settings is not None:
        raw.update(global_settings)
    return ConfigEditSession(raw)


@pytest.mark.parametrize("template_case", ["missing", "invalid", "area_no_overlap"])
def test_album_start_skips_existing_template_preflight_when_users_clean(tmp_path: Path, template_case: str) -> None:
    templates = tmp_path / "templates"
    templates.mkdir()
    selected_area: list[RawValue] | None = None
    file_id = "existing"
    if template_case == "invalid":
        (templates / "existing.png").write_bytes(b"not an image")
    elif template_case == "area_no_overlap":
        (templates / "existing.png").write_bytes(make_png(2, 2))
        selected_area = [5, 0, 1, 1]
    session = _session(_raw_user("alice", file_id=file_id, selected_area=selected_area))
    assert not session.has_unsaved_changes()
    global_file = tmp_path / "global.json"
    users_file = tmp_path / "users.json"

    request = SaveRequest.resolve(session, "album_start")
    assert request.check == (Section.GLOBAL, Section.USERS)
    assert request.write == ()
    result = save_session(
        session.snapshot(),
        global_file=global_file,
        users_file=users_file,
        templates_dir=templates,
        request=request,
    )

    assert result.success
    assert result.saved_scopes == frozenset()
    assert not global_file.exists()
    assert not users_file.exists()
    if template_case in {"invalid", "area_no_overlap"}:
        assert (templates / "existing.png").exists()

    start = save_session(
        session.snapshot(),
        global_file=global_file,
        users_file=users_file,
        templates_dir=templates,
        request=SaveRequest.resolve(session, "start"),
    )
    assert not start.success
    if template_case == "area_no_overlap":
        assert [(issue.path, issue.code) for issue in start.issues] == [(("selected_area",), "area_no_overlap")]
    else:
        assert [issue.path for issue in start.issues] == [("_template_source",)]
    assert not global_file.exists()
    assert not users_file.exists()


def test_album_start_saves_dirty_global_with_clean_users_without_template_preflight(tmp_path: Path) -> None:
    templates = tmp_path / "templates"
    session = _session(_raw_user("alice", file_id="missing"))
    session.set_value(None, ("check_update",), False)
    assert session.has_global_changes()
    assert not session.has_users_changes()
    global_file = tmp_path / "global.json"
    users_file = tmp_path / "users.json"

    result = save_session(
        session.snapshot(),
        global_file=global_file,
        users_file=users_file,
        templates_dir=templates,
        request=SaveRequest.resolve(session, "album_start"),
    )

    assert result.success
    assert result.saved_scopes == {Section.GLOBAL}
    assert json.loads(global_file.read_text(encoding="utf-8"))["check_update"] is False
    assert not users_file.exists()


def test_album_start_requires_at_least_one_user(tmp_path: Path) -> None:
    session = ConfigEditSession({"check_update": False})
    global_file = tmp_path / "global.json"
    users_file = tmp_path / "users.json"

    result = save_session(
        session.snapshot(),
        global_file=global_file,
        users_file=users_file,
        templates_dir=tmp_path / "templates",
        request=SaveRequest.resolve(session, "album_start"),
    )

    assert not result.success
    assert result.saved_scopes == frozenset()
    assert [(issue.user_key, issue.path) for issue in result.issues] == [(None, ())]
    assert result.issues[0].message == tr("config.save.no_users")
    assert not global_file.exists()
    assert not users_file.exists()


@pytest.mark.parametrize(
    ("raw_global", "users", "expected_path", "expected_user_count"),
    [
        (
            {"proxy": "https://localhost:10809"},
            [_raw_user("alice", file_id="missing")],
            ("proxy",),
            0,
        ),
        (
            None,
            [_raw_user("", file_id="missing")],
            ("identifier",),
            1,
        ),
        (
            None,
            [_raw_user("alice", file_id="missing", token="")],
            ("credentials", "token"),
            1,
        ),
        (
            None,
            [_raw_user("alice", file_id="missing"), _raw_user("alice", file_id="other")],
            ("identifier",),
            2,
        ),
    ],
)
def test_album_start_validates_structure_without_reading_templates(
    tmp_path: Path,
    raw_global: dict[str, RawValue] | None,
    users: list[dict[str, RawValue]],
    expected_path: tuple[str, ...],
    expected_user_count: int,
) -> None:
    session = _session(*users, global_settings=raw_global)
    assert not session.has_unsaved_changes()
    global_file = tmp_path / "global.json"
    users_file = tmp_path / "users.json"

    result = save_session(
        session.snapshot(),
        global_file=global_file,
        users_file=users_file,
        templates_dir=tmp_path / "templates",
        request=SaveRequest.resolve(session, "album_start"),
    )

    assert not result.success
    assert result.saved_scopes == frozenset()
    assert expected_path in [issue.path for issue in result.issues]
    assert len([issue for issue in result.issues if issue.path == expected_path]) == max(1, expected_user_count)
    assert not global_file.exists()
    assert not users_file.exists()
    assert all("redacted-test-token" not in issue.message for issue in result.issues)


def test_album_start_imports_and_saves_dirty_users(tmp_path: Path) -> None:
    source = tmp_path / "source.png"
    image = make_png()
    source.write_bytes(image)
    session = make_session(file_id="", source=source, identifier="alice")
    session.set_value(None, ("check_update",), False)
    snapshot = session.snapshot()
    global_file = tmp_path / "global.json"
    users_file = tmp_path / "users.json"
    templates_dir = tmp_path / "templates"

    result = save_session(
        snapshot,
        global_file=global_file,
        users_file=users_file,
        templates_dir=templates_dir,
        request=SaveRequest.resolve(session, "album_start"),
    )

    assert result.success
    assert result.saved_scopes == {Section.GLOBAL, Section.USERS}
    saved = UsersConfig.model_validate_json(users_file.read_text(encoding="utf-8")).users[0]
    assert saved.identifier == "alice"
    file_id = saved.template.file_id
    assert UUID(file_id).version == 4
    assert snapshot.users[0].fields[("template", "file_id")] == file_id
    assert (templates_dir / f"{file_id}.png").read_bytes() == image
    assert json.loads(global_file.read_text(encoding="utf-8"))["check_update"] is False


def test_album_start_dirty_users_still_preflights_existing_template(tmp_path: Path) -> None:
    session = _session(_raw_user("alice", file_id="existing"))
    session.set_value("user-1", ("min_paint_charges",), "45")
    assert session.has_users_changes()
    global_file = tmp_path / "global.json"
    users_file = tmp_path / "users.json"

    result = save_session(
        session.snapshot(),
        global_file=global_file,
        users_file=users_file,
        templates_dir=tmp_path / "templates",
        request=SaveRequest.resolve(session, "album_start"),
    )

    assert not result.success
    assert result.saved_scopes == frozenset()
    assert [(issue.user_key, issue.path) for issue in result.issues] == [("user-1", ("_template_source",))]
    assert not global_file.exists()
    assert not users_file.exists()


def test_album_start_dirty_users_fail_normally_without_writing_global(tmp_path: Path) -> None:
    session = make_session(file_id="existing", source=tmp_path / "missing.png")
    session.set_value(None, ("check_update",), False)
    global_file = tmp_path / "global.json"
    users_file = tmp_path / "users.json"

    result = save_session(
        session.snapshot(),
        global_file=global_file,
        users_file=tmp_path / "users.json",
        templates_dir=tmp_path / "templates",
        request=SaveRequest.resolve(session, "album_start"),
    )

    assert not result.success
    assert result.saved_scopes == frozenset()
    assert [(issue.user_key, issue.path) for issue in result.issues] == [("user-1", ("_template_source",))]
    assert not global_file.exists()
    assert not users_file.exists()
