import json
import os
from pathlib import Path
from uuid import UUID, uuid4

import pytest

import app.config.model as config_module
import app.config.templates as store
from app.config import UsersConfig
from app.gui.config.persistence import SaveRequest, save_session
from app.gui.config.sections import Section
from app.gui.config.validation import validate_users
from tests.config.persistence.helpers import make_png, make_session, save_all, symlink_to


@pytest.mark.usefixtures("publication")
@pytest.mark.parametrize("old_id", ["", "previous"])
def test_save_uses_uuid_on_snapshot_only(tmp_path: Path, old_id: str) -> None:
    source = tmp_path / "new-template.png"
    image = make_png()
    source.write_bytes(image)
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"
    session = make_session(file_id=old_id, source=source, selected_area=(1, 1, 4, 5))
    session.set_value(session.users[0].key, ("template", "alias"), "My image")
    snapshot = session.snapshot()

    result = save_session(
        snapshot,
        request=SaveRequest.resolve(session, "all"),
        global_file=tmp_path / "global.json",
        users_file=config_file,
        templates_dir=templates_dir,
    )

    assert result.success
    assert result.saved_scopes == {Section.USERS}
    assert UsersConfig._cache is None
    file_id = UsersConfig.model_validate_json(config_file.read_bytes()).users[0].template.file_id
    assert UUID(file_id).version == 4
    assert snapshot.users[0].fields[("template", "file_id")] == file_id
    assert session.users[0].fields[("template", "file_id")] == old_id
    assert (templates_dir / f"{file_id}.png").read_bytes() == image
    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert saved["users"][0]["template"]["file_id"] == file_id
    assert saved["users"][0]["template"]["alias"] == "My image"
    assert "_template_source" not in saved["users"][0]
    assert saved["users"][0]["selected_area"] == [1, 1, 4, 5]
    assert sorted(path.name for path in templates_dir.iterdir()) == [f"{file_id}.png"]
    session.accept_saved_users(snapshot)
    assert save_all(session, config_file, templates_dir).success
    assert json.loads(config_file.read_text("utf-8"))["users"][0]["template"]["file_id"] == file_id


@pytest.mark.usefixtures("publication")
def test_config_replace_failure_removes_new_template_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "new.png"
    source.write_bytes(make_png())
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"

    def fail_config_replace(source_path: str | Path, destination: str | Path) -> None:
        assert Path(source_path).is_file()
        assert Path(destination) == config_file
        (target,) = templates_dir.glob("*.png")
        assert target.read_bytes() == source.read_bytes()
        raise OSError("config replace blocked")

    monkeypatch.setattr(os, "replace", fail_config_replace)
    result = save_all(make_session(file_id="new", source=source), config_file, templates_dir)

    assert "config replace blocked" in result.issues[0].message
    assert not config_file.exists()
    assert not templates_dir.exists()


@pytest.mark.parametrize("replace_before_failure", [False, True])
def test_later_import_failure_rolls_back_all_attempted_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace_before_failure: bool
) -> None:
    first_source = tmp_path / "first-source.png"
    second_source = tmp_path / "second-source.png"
    first_source.write_bytes(make_png(color=(1, 2, 3, 255)))
    second_source.write_bytes(make_png(color=(4, 5, 6, 255)))
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    first_target = templates_dir / "first.png"
    first_id, second_id = uuid4(), uuid4()
    monkeypatch.setattr(store, "uuid4", iter((first_id, second_id)).__next__)
    second_target = templates_dir / f"{second_id}.png"
    original = b"original first template"
    first_target.write_bytes(original)
    config_file = tmp_path / "config.json"
    config_file.write_bytes(b"old config")
    session = make_session(file_id="first", source=first_source)
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "second-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(second.key, ("template", "file_id"), "second")
    session.set_value(second.key, ("_template_source",), str(second_source))
    cached = validate_users(session).config
    assert cached is not None
    monkeypatch.setattr(UsersConfig, "_cache", (cached, cached.model_dump()))
    link = os.link

    def fail_second_install(source_path: str | Path, destination: str | Path) -> None:
        if Path(destination) == second_target and Path(source_path).suffix == ".stage":
            if replace_before_failure:
                link(source_path, destination)
            raise OSError("second template replacement failed")
        link(source_path, destination)

    monkeypatch.setattr(os, "link", fail_second_install)

    result = save_all(session, config_file, templates_dir)

    assert not result.success
    assert result.issues[0].user_key == second.key
    assert result.issues[0].path == ("_template_source",)
    assert "second template replacement failed" in result.issues[0].message
    assert first_target.read_bytes() == original
    assert not second_target.exists()
    assert config_file.read_bytes() == b"old config"
    assert UsersConfig.load() is cached
    assert sorted(path.name for path in templates_dir.iterdir()) == ["first.png"]


@pytest.mark.parametrize("entry_kind", ["file", "symlink", "dangling_symlink", "directory"])
def test_import_rejects_occupied_uuid(tmp_path: Path, entry_kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    image = make_png()
    source = tmp_path / "source.png"
    source.write_bytes(image)
    occupied = uuid4()
    monkeypatch.setattr(store, "uuid4", lambda: occupied)
    target = templates_dir / f"{occupied}.png"
    original = make_png(1, 1)
    if entry_kind == "file":
        target.write_bytes(original)
    elif entry_kind == "directory":
        target.mkdir()
        (target / "marker").write_bytes(original)
    else:
        symlink_to(target, source if entry_kind == "symlink" else tmp_path / "missing")
    config_file = tmp_path / "config.json"
    session = make_session(file_id="previous", source=source)

    result = save_all(session, config_file, templates_dir)

    assert [(issue.user_key, issue.path) for issue in result.issues] == [(session.users[0].key, ("_template_source",))]
    assert not config_file.exists()
    assert list(templates_dir.iterdir()) == [target]
    if entry_kind == "file":
        assert target.read_bytes() == original
    elif entry_kind == "directory":
        assert (target / "marker").read_bytes() == original
    else:
        assert target.is_symlink()
        assert source.read_bytes() == image


@pytest.mark.parametrize("same_path", [False, True])
def test_imports_read_each_source_once_but_get_independent_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_path: bool
) -> None:
    templates_dir = tmp_path / "templates"
    image = make_png()
    source = tmp_path / "one.png"
    other = source if same_path else tmp_path / "two.png"
    source.write_bytes(image)
    other.write_bytes(image)
    session = make_session(file_id="old", source=source)
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "second-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(second.key, ("_template_source",), str(other))
    config_file = tmp_path / "config.json"
    read_bytes = Path.read_bytes

    def mutate_after_read(path: Path) -> bytes:
        data = read_bytes(path)
        if path in (source, other):
            path.write_bytes(b"changed after reading")
        return data

    monkeypatch.setattr(Path, "read_bytes", mutate_after_read)
    result = save_all(session, config_file, templates_dir)

    assert result.success
    saved = json.loads(config_file.read_text("utf-8"))
    ids = {user["template"]["file_id"] for user in saved["users"]}
    assert len(ids) == 2
    assert set(templates_dir.iterdir()) == {templates_dir / f"{file_id}.png" for file_id in ids}
    source.write_bytes(image)
    assert save_all(make_session(file_id="", source=source), config_file, templates_dir).success
    new_id = json.loads(config_file.read_text("utf-8"))["users"][0]["template"]["file_id"]
    assert new_id not in ids
    target = templates_dir / f"{new_id}.png"
    for previous in ids:
        assert (templates_dir / f"{previous}.png").read_bytes() == image
    config_module.read_users_document(config_file, startup_templates_dir=templates_dir)
    assert list(templates_dir.iterdir()) == [target]
    assert target.read_bytes() == image


@pytest.mark.parametrize("exists", [False, True])
def test_failure_after_config_replace_keeps_referenced_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool
) -> None:
    source = tmp_path / "new.png"
    image = make_png()
    source.write_bytes(image)
    config_file = tmp_path / "config.json"
    if exists:
        config_file.write_bytes(b"old config")
    templates_dir = tmp_path / "templates"
    replace = os.replace

    def fail_after_replace(source_path: str | Path, destination: str | Path) -> None:
        replace(source_path, destination)
        if Path(destination) == config_file:
            raise OSError("error after config commit")

    monkeypatch.setattr(os, "replace", fail_after_replace)
    result = save_all(make_session(file_id="old", source=source), config_file, templates_dir)

    assert not result.success
    saved = json.loads(config_file.read_text("utf-8"))
    target = templates_dir / f"{saved['users'][0]['template']['file_id']}.png"
    assert list(templates_dir.iterdir()) == [target]
    assert target.read_bytes() == image


@pytest.mark.usefixtures("publication")
def test_collision_during_install_never_overwrites_or_removes_other_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "new.png"
    source.write_bytes(make_png())
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"
    link = os.link

    def racing_link(stage: Path, destination: Path) -> None:
        destination.write_bytes(b"someone else's file")
        link(stage, destination)

    monkeypatch.setattr(os, "link", racing_link)
    result = save_all(make_session(file_id="", source=source), config_file, templates_dir)

    assert result.issues[0].path == ("_template_source",)
    assert not config_file.exists()
    (target,) = templates_dir.iterdir()
    assert target.read_bytes() == b"someone else's file"


def test_config_failure_rolls_back_only_new_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    image = make_png()
    reused = templates_dir / f"{uuid4()}.png"
    reused.write_bytes(image)
    legacy = templates_dir / "old.png"
    legacy.write_bytes(make_png(1, 1))
    session = make_session(file_id="old", source=reused)
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "second-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    source = tmp_path / "new.png"
    source.write_bytes(make_png(3, 3))
    session.set_value(second.key, ("_template_source",), str(source))
    config_file = tmp_path / "config.json"
    config_file.write_bytes(b"old config")

    def fail_commit(source_path: str | Path, destination: str | Path) -> None:
        assert Path(source_path).is_file()
        assert Path(destination) == config_file
        raise OSError("commit refused")

    monkeypatch.setattr(os, "replace", fail_commit)
    result = save_all(session, config_file, templates_dir)

    assert "commit refused" in result.issues[0].message
    assert config_file.read_bytes() == b"old config"
    assert set(templates_dir.iterdir()) == {reused, legacy}
    assert reused.read_bytes() == image
    assert legacy.read_bytes() == make_png(1, 1)
