import binascii
import errno
import json
import os
import struct
import zlib
from hashlib import sha256
from pathlib import Path

import pytest

import app.config as config_module
from app.config import Config
from app.gui.config.persistence import SaveResult, save_session
from app.gui.config.session import ConfigEditSession
from app.gui.config.validation import validate_session


@pytest.fixture(autouse=True)
def reset_config_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Config, "_cache", None)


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
    user = session.users[0]
    session.set_value(user.key, ("identifier",), identifier)
    session.set_value(user.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(user.key, ("template", "file_id"), file_id)
    if source is not None:
        session.set_value(user.key, ("_template_source",), str(source))
    if selected_area is not None:
        session.set_value(user.key, ("selected_area",), ",".join(str(value) for value in selected_area))
    return session


def _save(session: ConfigEditSession, config_file: Path, templates_dir: Path) -> SaveResult:
    return save_session(session.snapshot(), config_file=config_file, templates_dir=templates_dir)


def test_migrate_shared_legacy_images_preserves_aliases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "images"
    directory.mkdir()
    data = _png()
    digest = sha256(data).hexdigest()
    path = tmp_path / "config.json"
    users = []
    for name in ("old", "renamed", "cleared"):
        (directory / f"{name}.png").write_bytes(data)
        template = {"file_id": name, "coords": {"tlx": 1, "tly": 2, "pxx": 3, "pxy": 4}}
        if name != "old":
            template["alias"] = "Custom" if name == "renamed" else None
        users.append({"identifier": name, "credentials": {"token": "test"}, "template": template})
    path.write_text(json.dumps({"users": users}), encoding="utf-8")
    monkeypatch.setattr(config_module, "CONFIG_FILE", path)
    monkeypatch.setattr(config_module, "TEMPLATES_DIR", directory)
    config = Config.load()
    assert [user.template.alias for user in config.users] == ["old", "Custom", None]
    assert {user.template.file_id for user in config.users} == {digest}
    assert (directory / f"{digest}.png").read_bytes() == data
    assert (directory / "old.png").read_bytes() == data
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert {user["template"]["file_id"] for user in saved["users"]} == {digest}
    assert config_module.read_config_document(path, directory) == saved


@pytest.mark.parametrize("old_id", ["", "previous"])
def test_save_uses_content_id_on_snapshot_only(tmp_path: Path, old_id: str) -> None:
    source = tmp_path / "new-template.png"
    image = _png()
    source.write_bytes(image)
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"
    session = _session(file_id=old_id, source=source, selected_area=(1, 1, 4, 5))
    session.set_value(session.users[0].key, ("template", "alias"), "My image")
    file_id = sha256(image).hexdigest()
    snapshot = session.snapshot()

    result = save_session(snapshot, config_file=config_file, templates_dir=templates_dir)

    assert result.success
    assert Config._cache is not None
    assert snapshot.users[0].fields[("template", "file_id")] == file_id
    assert session.users[0].fields[("template", "file_id")] == old_id
    assert (templates_dir / f"{file_id}.png").read_bytes() == image
    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert saved["users"][0]["template"]["file_id"] == file_id
    assert saved["users"][0]["template"]["alias"] == "My image"
    assert "_template_source" not in saved["users"][0]
    assert saved["users"][0]["selected_area"] == [1, 1, 4, 5]
    assert sorted(path.name for path in templates_dir.iterdir()) == [f"{file_id}.png"]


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


def test_config_replace_failure_removes_new_template_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "new.png"
    source.write_bytes(_png())
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"
    replace = config_module.os.replace

    def fail_config_replace(source_path: str | Path, destination: str | Path) -> None:
        if Path(destination) == config_file:
            raise OSError("config replace blocked")
        replace(source_path, destination)

    monkeypatch.setattr(config_module.os, "replace", fail_config_replace)
    result = _save(_session(file_id="new", source=source), config_file, templates_dir)

    assert not result.success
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
        file_id = sha256(content).hexdigest()
        assert user["template"]["file_id"] == file_id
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
def test_shared_template_uses_later_import_for_each_users_selection(tmp_path: Path, selection_x: int) -> None:
    source = tmp_path / "source.png"
    image = _png(2, 2)
    source.write_bytes(image)
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "shared.png"
    original = _png(1, 1)
    target.write_bytes(original)
    config_file = tmp_path / "config.json"
    file_id = sha256(image).hexdigest()
    session = _session(file_id=file_id, selected_area=(selection_x, 0, 1, 1))
    importer = session.add_user()
    session.set_value(importer.key, ("identifier",), "import-user")
    session.set_value(importer.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(importer.key, ("template", "file_id"), "shared")
    session.set_value(importer.key, ("_template_source",), str(source))
    session.set_value(importer.key, ("selected_area",), "0,0,1,1")

    result = _save(session, config_file, templates_dir)

    if selection_x == 1:
        assert result.success
        assert (templates_dir / f"{file_id}.png").read_bytes() == image
        saved = json.loads(config_file.read_text("utf-8"))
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
    second_target = templates_dir / f"{sha256(second_source.read_bytes()).hexdigest()}.png"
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
    cached = validate_session(session).config
    assert cached is not None
    monkeypatch.setattr(Config, "_cache", cached)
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
    assert Config._cache is cached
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
    for image in (alias_image, actual_image):
        assert (templates_dir / f"{sha256(image).hexdigest()}.png").read_bytes() == image
    saved = json.loads(config_file.read_text("utf-8"))
    assert {user["template"]["file_id"]: user["selected_area"] for user in saved["users"]} == {
        sha256(alias_image).hexdigest(): [1, 0, 1, 1],
        sha256(actual_image).hexdigest(): [2, 0, 1, 1],
    }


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
        assert {user["template"]["file_id"] for user in saved["users"]} == {"alias", sha256(replacement).hexdigest()}
        assert config_file.exists()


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
def test_import_rejects_occupied_digest_without_modifying_it(tmp_path: Path, entry_kind: str) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    image = _png()
    source = tmp_path / "source.png"
    source.write_bytes(image)
    target = templates_dir / f"{sha256(image).hexdigest()}.png"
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
def test_matching_content_is_read_once_per_source_and_reused(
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
    file_id = sha256(image).hexdigest()
    target = templates_dir / f"{file_id}.png"
    read_bytes = Path.read_bytes

    def mutate_after_read(path: Path) -> bytes:
        data = read_bytes(path)
        if path in (source, other):
            path.write_bytes(b"changed after reading")
        return data

    monkeypatch.setattr(Path, "read_bytes", mutate_after_read)
    result = _save(session, config_file, templates_dir)

    assert result.success
    assert list(templates_dir.iterdir()) == [target]
    assert target.read_bytes() == image
    saved = json.loads(config_file.read_text("utf-8"))
    assert [user["template"]["file_id"] for user in saved["users"]] == [file_id, file_id]
    before = target.stat()
    source.write_bytes(image)
    assert _save(_session(file_id="", source=source), config_file, templates_dir).success
    assert target.stat().st_ino == before.st_ino
    assert target.stat().st_mtime_ns == before.st_mtime_ns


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


def test_collision_during_install_never_overwrites_or_removes_other_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "new.png"
    source.write_bytes(_png())
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"
    target = templates_dir / f"{sha256(source.read_bytes()).hexdigest()}.png"
    link = os.link

    def racing_link(stage: Path, destination: Path) -> None:
        destination.write_bytes(b"someone else's file")
        link(stage, destination)

    monkeypatch.setattr(os, "link", racing_link)
    result = _save(_session(file_id="", source=source), config_file, templates_dir)

    assert result.issues[0].path == ("_template_source",)
    assert not config_file.exists()
    assert list(templates_dir.iterdir()) == [target]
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
    reused = templates_dir / f"{sha256(image).hexdigest()}.png"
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


@pytest.mark.parametrize("scenario", ["success", "collision", "rollback"])
def test_import_without_hard_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    source = tmp_path / "source.png"
    source.write_bytes(_png())
    directory = tmp_path / "templates"
    target = directory / f"{sha256(_png()).hexdigest()}.png"
    config = tmp_path / "config.json"

    def unsupported(stage: Path, destination: Path) -> None:
        assert stage.read_bytes() == _png()
        if scenario == "collision":
            destination.write_bytes(b"other")
        raise OSError(errno.ENOTSUP, "Hard links unavailable")

    def fail_replace(source: Path, destination: Path) -> None:
        assert Path(destination) == config
        assert Path(source).is_file()
        raise OSError(errno.ENOSPC, "Disk full")

    monkeypatch.setattr(os, "link", unsupported)
    if scenario == "rollback":
        monkeypatch.setattr(os, "replace", fail_replace)
    result = _save(_session(file_id="", source=source), config, directory)
    assert result.success == config.exists() == (scenario == "success")
    if scenario == "rollback":
        assert not directory.exists()
    else:
        assert list(directory.iterdir()) == [target]
        assert target.read_bytes() == (_png() if scenario == "success" else b"other")


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS])
def test_migration_failure_keeps_original_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    config = tmp_path / "config.json"
    legacy = tmp_path / "old.png"
    legacy.write_bytes(_png())
    validated = validate_session(_session(file_id="old")).config
    assert validated is not None
    validated.save(path=config)
    original = config.read_bytes()
    monkeypatch.setattr(config_module, "CONFIG_FILE", config)
    monkeypatch.setattr(config_module, "TEMPLATES_DIR", tmp_path)
    monkeypatch.setattr(Config, "_cache", None)

    def fail_replace(source: Path, destination: Path) -> None:
        assert Path(destination) == config
        assert Path(source).is_file()
        raise OSError(code, "Cannot write configuration")

    assert Config.settings().users[0].template.file_id == "old"
    monkeypatch.setattr(os, "replace", fail_replace)
    assert Config.load().users[0].template.file_id == "old"
    assert config.read_bytes() == original
    assert set(tmp_path.iterdir()) == {config, legacy}
