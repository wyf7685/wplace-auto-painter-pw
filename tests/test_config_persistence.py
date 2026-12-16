import binascii
import errno
import json
import os
import struct
import zlib
from pathlib import Path
from uuid import UUID, uuid4

import pytest

import app.config as config_module
import app.template_store as store
from app.config import GlobalConfig, UsersConfig
from app.gui.config.persistence import SaveRequest, SaveResult, save_session
from app.gui.config.session import ConfigEditSession
from app.gui.config.validation import validate_users


@pytest.fixture(autouse=True)
def reset_config_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(GlobalConfig, "_cache", None)
    monkeypatch.setattr(UsersConfig, "_cache", None)


def _png(width: int = 2, height: int = 2, color: tuple[int, int, int, int] = (12, 34, 56, 255)) -> bytes:
    def chunk(name: bytes, content: bytes) -> bytes:
        body = name + content
        return struct.pack(">I", len(content)) + body + struct.pack(">I", binascii.crc32(body) & 0xFFFFFFFF)

    scanline = b"\x00" + bytes(color) * width
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(scanline * height))
        + chunk(b"IEND", b"")
    )


def _session(
    *,
    file_id: str,
    source: Path | None = None,
    identifier: str = "persist-user",
    selected_area: tuple[int, int, int, int] | None = None,
) -> ConfigEditSession:
    session = ConfigEditSession()
    user = session.add_user()
    session.set_value(user.key, ("identifier",), identifier)
    session.set_value(user.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(user.key, ("template", "file_id"), file_id)
    if source is not None:
        session.set_value(user.key, ("_template_source",), str(source))
    if selected_area is not None:
        session.set_value(user.key, ("selected_area",), ",".join(str(value) for value in selected_area))
    return session


def _save(session: ConfigEditSession, config_file: Path, templates_dir: Path) -> SaveResult:
    return save_session(
        session.snapshot(),
        request=SaveRequest.resolve(session, "all"),
        global_file=config_file.parent / "global.json",
        users_file=config_file,
        templates_dir=templates_dir,
    )


def test_upgrade_readiness_uses_committed_split_and_template_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = tmp_path / "global.json"
    users = tmp_path / "users.json"
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_FILE", settings)
    monkeypatch.setattr(config_module, "USERS_CONFIG_FILE", users)
    monkeypatch.setattr(config_module, "TEMPLATES_DIR", tmp_path)
    assert config_module.migration_complete()
    legacy = tmp_path / "config.json"
    config = validate_users(_session(file_id="old")).config
    assert config is not None
    config.save(path=legacy)
    settings.write_text("{}", encoding="utf-8")
    assert not config_module.migration_complete()
    users.write_bytes(legacy.read_bytes())
    (tmp_path / "old.png").write_bytes(_png())
    assert not config_module.migration_complete()
    assert users.read_bytes() == legacy.read_bytes()
    config_module.read_users_document(users, tmp_path)
    assert config_module.migration_complete()
    users.write_text("{", encoding="utf-8")
    assert not config_module.migration_complete()


def test_legacy_migration_preserves_shared_reference(tmp_path: Path) -> None:
    data = _png()
    source = tmp_path / "123e4567-e89b-12d3-a456-426614174000.png"
    source.write_bytes(data)
    path = tmp_path / "config.json"
    config = validate_users(_session(file_id=source.stem)).config
    assert config is not None
    config.users.append(config.users[0].model_copy(update={"identifier": "second"}))
    config.save(path=path)
    document = config_module.read_users_document(path, tmp_path)
    first, second = document["users"]
    file_id = first["template"]["file_id"]
    assert UUID(file_id).version == 4
    assert second["template"]["file_id"] == file_id
    assert (tmp_path / f"{file_id}.png").read_bytes() == source.read_bytes() == data


@pytest.mark.parametrize("with_images", [True, False])
def test_migrate_shared_legacy_images_preserves_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_images: bool
) -> None:
    directory = tmp_path / "images"
    directory.mkdir()
    data = _png()
    path = tmp_path / "config.json"
    users = []
    templates = []
    for name in ("old", "renamed", "cleared"):
        if with_images:
            (directory / f"{name}.png").write_bytes(data)
        template = {"file_id": name, "coords": {"tlx": 1, "tly": 2, "pxx": 3, "pxy": 4}}
        if name != "old":
            template["alias"] = "Custom" if name == "renamed" else None
        templates.append(template)
        users.append({"identifier": name, "credentials": {"token": "test"}, "template": template})
    document = {"users": users, "extension": {"keep": True}}
    path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(config_module, "USERS_CONFIG_FILE", path)
    monkeypatch.setattr(config_module, "TEMPLATES_DIR", directory)
    config = UsersConfig.load()
    assert [user.template.alias for user in config.users] == ["old", "Custom", None]
    templates[0]["alias"] = "old"
    if with_images:
        for template, user in zip(templates, config.users, strict=True):
            file_id = user.template.file_id
            assert UUID(file_id).version == 4
            template["file_id"] = file_id
            assert (directory / f"{file_id}.png").read_bytes() == data
        assert (directory / "old.png").read_bytes() == data
    assert [user.template.file_id for user in config.users] == [template["file_id"] for template in templates]
    assert json.loads(path.read_text(encoding="utf-8")) == document
    before = path.stat().st_mtime_ns
    assert config_module.read_users_document(path, directory) == document
    assert path.stat().st_mtime_ns == before


@pytest.fixture(params=[True, False], ids=["link", "fallback"])
def publication(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    def unsupported(_stage: Path, _destination: Path) -> None:
        raise OSError(errno.ENOTSUP, "Hard links unavailable")

    if not request.param:
        monkeypatch.setattr(os, "link", unsupported)


@pytest.mark.usefixtures("publication")
@pytest.mark.parametrize("old_id", ["", "previous"])
def test_save_uses_uuid_on_snapshot_only(tmp_path: Path, old_id: str) -> None:
    source = tmp_path / "new-template.png"
    image = _png()
    source.write_bytes(image)
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"
    session = _session(file_id=old_id, source=source, selected_area=(1, 1, 4, 5))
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
    assert result.saved_scopes == {"users"}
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
    assert _save(session, config_file, templates_dir).success
    assert json.loads(config_file.read_text("utf-8"))["users"][0]["template"]["file_id"] == file_id


@pytest.mark.parametrize("image", [None, b"not an image"])
def test_unreadable_existing_template_blocks_save(tmp_path: Path, image: bytes | None) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "existing.png"
    if image is not None:
        target.write_bytes(image)
    config_file = tmp_path / "config.json"
    session = _session(file_id="existing")

    result = _save(session, config_file, templates_dir)

    assert not result.success
    assert (result.issues[0].user_key, result.issues[0].path) == (session.users[0].key, ("_template_source",))
    if image is not None:
        assert target.read_bytes() == image
    else:
        assert not target.exists()
    assert not config_file.exists()


@pytest.mark.parametrize("is_source", [False, True])
@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_nonregular_image_rejected_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, is_source: bool, kind: str
) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "existing.png"
    image = tmp_path / "source.png" if is_source else target
    if kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("Named pipes are unavailable.")
        os.mkfifo(image)
    else:
        image.mkdir()
    session = _session(file_id="existing", source=image if is_source else None)
    config_file = tmp_path / "config.json"
    read_bytes = Path.read_bytes

    def guarded_read(path: Path) -> bytes:
        if path == image:
            pytest.fail("Reading a nonregular image could block indefinitely")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", guarded_read)
    result = _save(session, config_file, templates_dir)

    assert [(issue.user_key, issue.path) for issue in result.issues] == [(session.users[0].key, ("_template_source",))]
    assert not config_file.exists()
    if is_source:
        assert not target.exists()


def test_invalid_later_user_does_not_write_earlier_import(tmp_path: Path) -> None:
    source = tmp_path / "first.png"
    source.write_bytes(_png())
    session = _session(file_id="", source=source, identifier="same-user")
    later = session.add_user()
    session.set_value(later.key, ("identifier",), "same-user")
    session.set_value(later.key, ("credentials", "token"), "must-not-appear-in-errors")
    session.set_value(later.key, ("template", "file_id"), "later")
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"

    result = _save(session, config_file, templates_dir)

    assert not result.success
    assert "must-not-appear-in-errors" not in " ".join(issue.message for issue in result.issues)
    assert not templates_dir.exists()
    assert not config_file.exists()


def test_selected_area_must_intersect_template_dimensions(tmp_path: Path) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "existing.png"
    image = _png(2, 2)
    target.write_bytes(image)
    config_file = tmp_path / "config.json"

    result = _save(_session(file_id="existing", selected_area=(2, 0, 1, 1)), config_file, templates_dir)

    assert not result.success
    assert result.issues[0].path == ("selected_area",)
    assert target.read_bytes() == image
    assert not config_file.exists()


@pytest.mark.usefixtures("publication")
def test_config_replace_failure_removes_new_template_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "new.png"
    source.write_bytes(_png())
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"

    def fail_config_replace(source_path: str | Path, destination: str | Path) -> None:
        assert Path(source_path).is_file()
        assert Path(destination) == config_file
        (target,) = templates_dir.glob("*.png")
        assert target.read_bytes() == source.read_bytes()
        raise OSError("config replace blocked")

    monkeypatch.setattr(os, "replace", fail_config_replace)
    result = _save(_session(file_id="new", source=source), config_file, templates_dir)

    assert "config replace blocked" in result.issues[0].message
    assert not config_file.exists()
    assert not templates_dir.exists()


def test_distinct_images_with_shared_old_id_are_independent(tmp_path: Path) -> None:
    first_source = tmp_path / "first.png"
    second_source = tmp_path / "second.png"
    first_source.write_bytes(_png(color=(1, 2, 3, 255)))
    second_source.write_bytes(_png(color=(3, 2, 1, 255)))
    session = _session(file_id="shared", source=first_source, identifier="first-user")
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "second-user")
    session.set_value(second.key, ("credentials", "token"), "another-not-real-token")
    session.set_value(second.key, ("template", "file_id"), "shared")
    session.set_value(second.key, ("_template_source",), str(second_source))
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"

    result = _save(session, config_file, templates_dir)

    assert result.success
    saved = json.loads(config_file.read_text("utf-8"))
    for user, source in zip(saved["users"], [first_source, second_source], strict=True):
        content = source.read_bytes()
        file_id = user["template"]["file_id"]
        assert UUID(file_id).version == 4
        assert (templates_dir / f"{file_id}.png").read_bytes() == content


@pytest.mark.parametrize("file_id", ["../escape", r"..\escape"])
def test_template_file_id_cannot_traverse_directories(tmp_path: Path, file_id: str) -> None:
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"

    result = _save(_session(file_id=file_id), config_file, templates_dir)

    assert not result.success
    assert result.issues[0].path == ("_template_source",)
    assert not config_file.exists()
    assert not templates_dir.exists()
    assert not (tmp_path / "escape.png").exists()


@pytest.mark.parametrize("selection_x", [1, 2])
def test_shared_source_validates_each_users_selection(tmp_path: Path, selection_x: int) -> None:
    source = tmp_path / "source.png"
    image = _png(2, 2)
    source.write_bytes(image)
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "shared.png"
    original = _png(1, 1)
    target.write_bytes(original)
    config_file = tmp_path / "config.json"
    session = _session(file_id="shared", source=source, selected_area=(selection_x, 0, 1, 1))
    importer = session.add_user()
    session.set_value(importer.key, ("identifier",), "import-user")
    session.set_value(importer.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(importer.key, ("template", "file_id"), "shared")
    session.set_value(importer.key, ("_template_source",), str(source))
    session.set_value(importer.key, ("selected_area",), "0,0,1,1")

    result = _save(session, config_file, templates_dir)

    if selection_x == 1:
        assert result.success
        saved = json.loads(config_file.read_text("utf-8"))
        for user in saved["users"]:
            assert (templates_dir / f"{user['template']['file_id']}.png").read_bytes() == image
        assert [user["selected_area"] for user in saved["users"]] == [[1, 0, 1, 1], [0, 0, 1, 1]]
    else:
        assert not result.success
        assert [(issue.user_key, issue.path) for issue in result.issues] == [(session.users[0].key, ("selected_area",))]
        assert not config_file.exists()
        assert list(templates_dir.iterdir()) == [target]
    assert target.read_bytes() == original


@pytest.mark.parametrize("replace_before_failure", [False, True])
def test_later_import_failure_rolls_back_all_attempted_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace_before_failure: bool
) -> None:
    first_source = tmp_path / "first-source.png"
    second_source = tmp_path / "second-source.png"
    first_source.write_bytes(_png(color=(1, 2, 3, 255)))
    second_source.write_bytes(_png(color=(4, 5, 6, 255)))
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
    session = _session(file_id="first", source=first_source)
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

    result = _save(session, config_file, templates_dir)

    assert not result.success
    assert result.issues[0].user_key == second.key
    assert result.issues[0].path == ("_template_source",)
    assert "second template replacement failed" in result.issues[0].message
    assert first_target.read_bytes() == original
    assert not second_target.exists()
    assert config_file.read_bytes() == b"old config"
    assert UsersConfig.load() is cached
    assert sorted(path.name for path in templates_dir.iterdir()) == ["first.png"]


def _symlink_to(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating symbolic links requires Windows privileges.")
        raise


@pytest.mark.parametrize("reverse_users", [False, True])
def test_link_and_referent_accept_independent_imports(tmp_path: Path, reverse_users: bool) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    actual = templates_dir / "actual.png"
    alias = templates_dir / "alias.png"
    actual.write_bytes(_png(1, 1))
    _symlink_to(alias, Path(actual.name))
    alias_source = tmp_path / "alias-source.png"
    actual_source = tmp_path / "actual-source.png"
    alias_image, actual_image = _png(2, 2), _png(3, 3)
    alias_source.write_bytes(alias_image)
    actual_source.write_bytes(actual_image)
    session = _session(file_id="alias", source=alias_source, selected_area=(1, 0, 1, 1))
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "actual-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(second.key, ("template", "file_id"), "actual")
    session.set_value(second.key, ("_template_source",), str(actual_source))
    session.set_value(second.key, ("selected_area",), "2,0,1,1")
    if reverse_users:
        session.users.reverse()
    config_file = tmp_path / "config.json"

    result = _save(session, config_file, templates_dir)

    assert result.success
    assert alias.is_symlink()
    assert alias.read_bytes() == actual.read_bytes() == _png(1, 1)
    saved = json.loads(config_file.read_text("utf-8"))
    assert {
        (templates_dir / f"{user['template']['file_id']}.png").read_bytes(): user["selected_area"]
        for user in saved["users"]
    } == {alias_image: [1, 0, 1, 1], actual_image: [2, 0, 1, 1]}


@pytest.mark.parametrize("reverse_users", [False, True])
@pytest.mark.parametrize(("old_width", "new_width"), [(2, 1), (1, 2)])
def test_unchanged_link_uses_original_referent_dimensions(
    tmp_path: Path, reverse_users: bool, old_width: int, new_width: int
) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    actual = templates_dir / "actual.png"
    alias = templates_dir / "alias.png"
    original = _png(old_width, 1)
    actual.write_bytes(original)
    _symlink_to(alias, Path(actual.name))
    source = tmp_path / "source.png"
    replacement = _png(new_width, 1)
    source.write_bytes(replacement)
    session = _session(file_id="alias", selected_area=(1, 0, 1, 1))
    alias_key = session.users[0].key
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "actual-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(second.key, ("template", "file_id"), "actual")
    session.set_value(second.key, ("_template_source",), str(source))
    if reverse_users:
        session.users.reverse()
    config_file = tmp_path / "config.json"

    result = _save(session, config_file, templates_dir)

    assert alias.is_symlink()
    assert alias.readlink() == Path(actual.name)
    if old_width == 1:
        assert [(issue.user_key, issue.path) for issue in result.issues] == [(alias_key, ("selected_area",))]
        assert actual.read_bytes() == original
        assert not config_file.exists()
    else:
        assert result.success
        assert alias.read_bytes() == original
        saved = json.loads(config_file.read_text("utf-8"))
        ids = {user["template"]["file_id"] for user in saved["users"]}
        assert "alias" in ids
        (replacement_id,) = ids - {"alias"}
        assert UUID(replacement_id).version == 4
        assert (templates_dir / f"{replacement_id}.png").read_bytes() == replacement


@pytest.mark.parametrize("reverse_users", [False, True])
def test_link_import_does_not_supply_referent_selection_dimensions(tmp_path: Path, reverse_users: bool) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    actual = templates_dir / "actual.png"
    alias = templates_dir / "alias.png"
    original = _png(1, 1)
    actual.write_bytes(original)
    _symlink_to(alias, Path(actual.name))
    source = tmp_path / "source.png"
    source.write_bytes(_png(2, 2))
    session = _session(file_id="alias", source=source)
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "actual-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(second.key, ("template", "file_id"), "actual")
    session.set_value(second.key, ("selected_area",), "1,0,1,1")
    if reverse_users:
        session.users.reverse()
    config_file = tmp_path / "config.json"

    result = _save(session, config_file, templates_dir)

    assert [(issue.user_key, issue.path) for issue in result.issues] == [(second.key, ("selected_area",))]
    assert alias.is_symlink()
    assert alias.readlink() == Path(actual.name)
    assert actual.read_bytes() == original
    assert not config_file.exists()


@pytest.mark.parametrize("entry_kind", ["file", "symlink", "dangling_symlink", "directory"])
def test_import_rejects_occupied_uuid(tmp_path: Path, entry_kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    image = _png()
    source = tmp_path / "source.png"
    source.write_bytes(image)
    occupied = uuid4()
    monkeypatch.setattr(store, "uuid4", lambda: occupied)
    target = templates_dir / f"{occupied}.png"
    original = _png(1, 1)
    if entry_kind == "file":
        target.write_bytes(original)
    elif entry_kind == "directory":
        target.mkdir()
        (target / "marker").write_bytes(original)
    else:
        _symlink_to(target, source if entry_kind == "symlink" else tmp_path / "missing")
    config_file = tmp_path / "config.json"
    session = _session(file_id="previous", source=source)

    result = _save(session, config_file, templates_dir)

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
    image = _png()
    source = tmp_path / "one.png"
    other = source if same_path else tmp_path / "two.png"
    source.write_bytes(image)
    other.write_bytes(image)
    session = _session(file_id="old", source=source)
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
    result = _save(session, config_file, templates_dir)

    assert result.success
    saved = json.loads(config_file.read_text("utf-8"))
    ids = {user["template"]["file_id"] for user in saved["users"]}
    assert len(ids) == 2
    assert set(templates_dir.iterdir()) == {templates_dir / f"{file_id}.png" for file_id in ids}
    source.write_bytes(image)
    assert _save(_session(file_id="", source=source), config_file, templates_dir).success
    new_id = json.loads(config_file.read_text("utf-8"))["users"][0]["template"]["file_id"]
    assert new_id not in ids
    target = templates_dir / f"{new_id}.png"
    for previous in ids:
        assert (templates_dir / f"{previous}.png").read_bytes() == image
    config_module.read_users_document(config_file, templates_dir, startup=True)
    assert list(templates_dir.iterdir()) == [target]
    assert target.read_bytes() == image


def test_cleanup_preserves_shared_templates_and_unmanaged_entries(tmp_path: Path) -> None:
    directory = tmp_path / "templates"
    directory.mkdir()
    shared = directory / f"{uuid4()}.png"
    legacy = directory / "original.png"
    orphan = directory / f"{uuid4()}.png"
    nested = directory / f"{uuid4()}.png"
    nested.mkdir()
    for path in (shared, legacy, orphan):
        path.write_bytes(_png())
    session = _session(file_id=shared.stem, source=legacy)
    second = session.add_user()
    session.set_value(second.key, ("credentials", "token"), "test")
    session.set_value(second.key, ("template", "file_id"), shared.stem)
    assert _save(session, tmp_path / "config.json", directory).success
    assert orphan.exists()
    config_module.read_users_document(tmp_path / "config.json", directory, startup=True)
    assert not orphan.exists()
    assert shared.read_bytes() == legacy.read_bytes() == _png()
    assert nested.is_dir()


def test_cleanup_preserves_templates_referenced_only_by_legacy_config(tmp_path: Path) -> None:
    legacy = tmp_path / "config.json"
    users = tmp_path / "users.json"
    previous, current, orphan = (tmp_path / f"{uuid4()}.png" for _ in range(3))
    for path in (previous, current, orphan):
        path.write_bytes(_png())
    assert _save(_session(file_id=previous.stem), legacy, tmp_path).success
    assert _save(_session(file_id=current.stem), users, tmp_path).success

    config_module.read_users_document(users, tmp_path, startup=True)
    assert previous.read_bytes() == current.read_bytes() == _png()
    assert not orphan.exists()


def test_cleanup_keeps_symlink_and_referenced_target(tmp_path: Path) -> None:
    target = tmp_path / f"{uuid4()}.png"
    target.write_bytes(_png())
    link = tmp_path / f"{uuid4()}.png"
    _symlink_to(link, target)
    assert _save(_session(file_id=link.stem), tmp_path / "config.json", tmp_path).success
    config_module.read_users_document(tmp_path / "config.json", tmp_path, startup=True)
    assert link.is_symlink()
    assert link.read_bytes() == _png()


def test_headless_startup_prunes_after_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "config.json"
    config = validate_users(_session(file_id="legacy")).config
    assert config is not None
    config.save(path=path)
    (tmp_path / "legacy.png").write_bytes(_png())
    unmanaged = tmp_path / "123e4567-e89b-12d3-a456-426614174000.png"
    unmanaged.write_bytes(_png())
    orphan = tmp_path / f"{uuid4()}.png"
    orphan.write_bytes(_png())
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
    monkeypatch.setattr(config_module, "USERS_CONFIG_FILE", path)
    monkeypatch.setattr(config_module, "TEMPLATES_DIR", tmp_path)
    monkeypatch.setattr(UsersConfig, "_cache", None)
    loaded = config_module.load_runtime_config(startup=True)
    assert not orphan.exists()
    assert unmanaged.read_bytes() == _png()
    assert (tmp_path / f"{loaded.users[0].template.file_id}.png").read_bytes() == _png()


@pytest.mark.parametrize("users", [[], [{"template": {"file_id": "invalid"}}]])
def test_startup_keeps_templates_without_valid_users(tmp_path: Path, users: list[object]) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"users": users}), encoding="utf-8")
    orphan = tmp_path / f"{uuid4()}.png"
    orphan.write_bytes(_png())
    config_module.read_users_document(path, tmp_path, startup=True)
    assert orphan.exists()


@pytest.mark.parametrize("exists", [False, True])
def test_failure_after_config_replace_keeps_referenced_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool
) -> None:
    source = tmp_path / "new.png"
    image = _png()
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
    result = _save(_session(file_id="old", source=source), config_file, templates_dir)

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
    source.write_bytes(_png())
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"
    link = os.link

    def racing_link(stage: Path, destination: Path) -> None:
        destination.write_bytes(b"someone else's file")
        link(stage, destination)

    monkeypatch.setattr(os, "link", racing_link)
    result = _save(_session(file_id="", source=source), config_file, templates_dir)

    assert result.issues[0].path == ("_template_source",)
    assert not config_file.exists()
    (target,) = templates_dir.iterdir()
    assert target.read_bytes() == b"someone else's file"


@pytest.mark.parametrize("bad_source", [None, b"not an image"])
def test_invalid_later_source_blocks_all_imports(tmp_path: Path, bad_source: bytes | None) -> None:
    source = tmp_path / "first.png"
    source.write_bytes(_png())
    session = _session(file_id="", source=source)
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "second-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    invalid = tmp_path / "invalid.png"
    if bad_source is not None:
        invalid.write_bytes(bad_source)
    session.set_value(second.key, ("_template_source",), str(invalid))
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"

    result = _save(session, config_file, templates_dir)

    assert [(issue.user_key, issue.path) for issue in result.issues] == [(second.key, ("_template_source",))]
    assert not config_file.exists()
    assert not templates_dir.exists()


def test_config_failure_rolls_back_only_new_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    image = _png()
    reused = templates_dir / f"{uuid4()}.png"
    reused.write_bytes(image)
    legacy = templates_dir / "old.png"
    legacy.write_bytes(_png(1, 1))
    session = _session(file_id="old", source=reused)
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "second-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    source = tmp_path / "new.png"
    source.write_bytes(_png(3, 3))
    session.set_value(second.key, ("_template_source",), str(source))
    config_file = tmp_path / "config.json"
    config_file.write_bytes(b"old config")

    def fail_commit(source_path: str | Path, destination: str | Path) -> None:
        assert Path(source_path).is_file()
        assert Path(destination) == config_file
        raise OSError("commit refused")

    monkeypatch.setattr(os, "replace", fail_commit)
    result = _save(session, config_file, templates_dir)

    assert "commit refused" in result.issues[0].message
    assert config_file.read_bytes() == b"old config"
    assert set(templates_dir.iterdir()) == {reused, legacy}
    assert reused.read_bytes() == image
    assert legacy.read_bytes() == _png(1, 1)


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS])
def test_migration_failure_keeps_original_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    config = tmp_path / "config.json"
    legacy = tmp_path / "old.png"
    legacy.write_bytes(_png())
    validated = validate_users(_session(file_id="old")).config
    assert validated is not None
    validated.save(path=config)
    original = config.read_bytes()
    monkeypatch.setattr(config_module, "USERS_CONFIG_FILE", config)
    monkeypatch.setattr(config_module, "TEMPLATES_DIR", tmp_path)
    monkeypatch.setattr(UsersConfig, "_cache", None)

    def fail_replace(source: Path, destination: Path) -> None:
        assert Path(destination) == config
        assert Path(source).is_file()
        raise OSError(code, "Cannot write configuration")

    monkeypatch.setattr(os, "replace", fail_replace)
    assert UsersConfig.load().users[0].template.file_id == "old"
    assert config.read_bytes() == original
    assert set(tmp_path.iterdir()) == {config, legacy}


@pytest.mark.parametrize("existing", [None, "global.json", "users.json"])
def test_split_only_writes_missing_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: str | None
) -> None:
    import app.config_storage as storage

    settings = tmp_path / "global.json"
    users = tmp_path / "users.json"
    legacy = tmp_path / "config.json"
    raw = {"language": "en_US", "unknown": 1, "users": [{"credentials": {"token": " draft "}}]}
    legacy.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(storage, "GLOBAL_CONFIG_FILE", settings)
    monkeypatch.setattr(storage, "USERS_CONFIG_FILE", users)
    if existing is not None:
        (tmp_path / existing).write_text("{}", encoding="utf-8")
    storage.migrate_legacy_config()
    assert set(tmp_path.iterdir()) == {settings, users, legacy}
    if existing == settings.name:
        assert storage.read_document(settings) == {}
    else:
        assert storage.read_document(settings) == {"language": "en_US", "unknown": 1, "$schema": ".global.schema.json"}
    if existing == users.name:
        assert storage.read_document(users) == {}
    else:
        assert storage.read_document(users)["users"] == raw["users"]
    users.write_text('{"users": []}', encoding="utf-8")
    storage.migrate_legacy_config()
    assert storage.read_document(users) == {"users": []}
    assert storage.read_document(legacy) == raw


def test_partial_save_retries_only_settings(tmp_path: Path) -> None:
    users = tmp_path / "users.json"
    session = _session(file_id="image")
    (tmp_path / "image.png").write_bytes(_png())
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
    assert result.saved_scopes == {"users"}
    session.accept_saved_users(snapshot)
    assert session.has_global_changes()
    assert not session.has_users_changes()
    (tmp_path / "image.png").unlink()
    assert _save(session, users, tmp_path).saved_scopes == {"global"}
    assert json.loads((tmp_path / "global.json").read_bytes())["language"] == "en_US"


@pytest.mark.parametrize("clearance", [None, " clearance-value "])
def test_only_storage_dumps_reveal_credentials(tmp_path: Path, clearance: str | None) -> None:
    from app.schemas import WplaceCredentials

    config = validate_users(_session(file_id=str(uuid4()))).config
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
    from app.schemas import WplaceCredentials

    users = tmp_path / "users.json"
    monkeypatch.setattr(config_module, "USERS_CONFIG_FILE", users)
    (tmp_path / "image.png").write_bytes(_png())
    assert _save(_session(file_id="image"), users, tmp_path).success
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
        request=SaveRequest.resolve(session, "users", runtime_active=True),
    )
    assert result.success
    assert UsersConfig.load().users[0].credentials == updated
    assert UsersConfig.load().users[0].min_paint_charges == 45
    session.set_value("user-1", ("identifier",), "renamed")
    session.set_value("user-1", ("credentials", "token"), "manual")
    assert _save(session, users, tmp_path).success
    assert UsersConfig.load().users[0].credentials.token.get_secret_value() == "manual"
    assert not UsersConfig.update_credentials("persist-user", expected, expected=updated)


def test_refresh_preserves_unknown_fields_and_only_publishes_successful_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.schemas import WplaceCredentials

    users = tmp_path / "users.json"
    monkeypatch.setattr(config_module, "USERS_CONFIG_FILE", users)
    monkeypatch.setattr(config_module, "TEMPLATES_DIR", tmp_path)
    config = validate_users(_session(file_id=str(uuid4()))).config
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


def test_large_legacy_template_can_migrate_and_start(tmp_path: Path) -> None:
    users = tmp_path / "users.json"
    session = _session(file_id="legacy")
    config = validate_users(session).config
    assert config is not None
    config.save(path=users)
    source = tmp_path / "legacy.png"
    source.write_bytes(_png())
    with source.open("ab") as stream:
        stream.truncate(32 * 1024 * 1024 + 1)
    document = config_module.read_users_document(users, tmp_path)
    migrated = config_module.UsersConfig.model_validate(document)
    file_id = migrated.users[0].template.file_id
    assert file_id != "legacy"
    assert (tmp_path / f"{file_id}.png").stat().st_size == source.stat().st_size
    session = _session(file_id=file_id)
    result = save_session(
        session.snapshot(),
        request=SaveRequest.resolve(session, "start"),
        global_file=tmp_path / "global.json",
        users_file=users,
        templates_dir=tmp_path,
    )
    assert result.success, result.error
