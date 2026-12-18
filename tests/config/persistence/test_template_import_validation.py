import json
import os
from pathlib import Path
from uuid import UUID

import pytest

from tests.config.persistence.helpers import make_png, make_session, save_all, symlink_to


@pytest.mark.parametrize("image", [None, b"not an image"])
def test_unreadable_existing_template_blocks_save(tmp_path: Path, image: bytes | None) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "existing.png"
    if image is not None:
        target.write_bytes(image)
    config_file = tmp_path / "config.json"
    session = make_session(file_id="existing")

    result = save_all(session, config_file, templates_dir)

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
    session = make_session(file_id="existing", source=image if is_source else None)
    config_file = tmp_path / "config.json"
    read_bytes = Path.read_bytes

    def guarded_read(path: Path) -> bytes:
        if path == image:
            pytest.fail("Reading a nonregular image could block indefinitely")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", guarded_read)
    result = save_all(session, config_file, templates_dir)

    assert [(issue.user_key, issue.path) for issue in result.issues] == [(session.users[0].key, ("_template_source",))]
    assert not config_file.exists()
    if is_source:
        assert not target.exists()


def test_invalid_later_user_does_not_write_earlier_import(tmp_path: Path) -> None:
    source = tmp_path / "first.png"
    source.write_bytes(make_png())
    session = make_session(file_id="", source=source, identifier="same-user")
    later = session.add_user()
    session.set_value(later.key, ("identifier",), "same-user")
    session.set_value(later.key, ("credentials", "token"), "must-not-appear-in-errors")
    session.set_value(later.key, ("template", "file_id"), "later")
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"

    result = save_all(session, config_file, templates_dir)

    assert not result.success
    assert "must-not-appear-in-errors" not in " ".join(issue.message for issue in result.issues)
    assert not templates_dir.exists()
    assert not config_file.exists()


def test_selected_area_must_intersect_template_dimensions(tmp_path: Path) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "existing.png"
    image = make_png(2, 2)
    target.write_bytes(image)
    config_file = tmp_path / "config.json"

    result = save_all(make_session(file_id="existing", selected_area=(2, 0, 1, 1)), config_file, templates_dir)

    assert not result.success
    assert result.issues[0].path == ("selected_area",)
    assert target.read_bytes() == image
    assert not config_file.exists()


def test_distinct_images_with_shared_old_id_are_independent(tmp_path: Path) -> None:
    first_source = tmp_path / "first.png"
    second_source = tmp_path / "second.png"
    first_source.write_bytes(make_png(color=(1, 2, 3, 255)))
    second_source.write_bytes(make_png(color=(3, 2, 1, 255)))
    session = make_session(file_id="shared", source=first_source, identifier="first-user")
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "second-user")
    session.set_value(second.key, ("credentials", "token"), "another-not-real-token")
    session.set_value(second.key, ("template", "file_id"), "shared")
    session.set_value(second.key, ("_template_source",), str(second_source))
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"

    result = save_all(session, config_file, templates_dir)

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

    result = save_all(make_session(file_id=file_id), config_file, templates_dir)

    assert not result.success
    assert result.issues[0].path == ("_template_source",)
    assert not config_file.exists()
    assert not templates_dir.exists()
    assert not (tmp_path / "escape.png").exists()


@pytest.mark.parametrize("selection_x", [1, 2])
def test_shared_source_validates_each_users_selection(tmp_path: Path, selection_x: int) -> None:
    source = tmp_path / "source.png"
    image = make_png(2, 2)
    source.write_bytes(image)
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "shared.png"
    original = make_png(1, 1)
    target.write_bytes(original)
    config_file = tmp_path / "config.json"
    session = make_session(file_id="shared", source=source, selected_area=(selection_x, 0, 1, 1))
    importer = session.add_user()
    session.set_value(importer.key, ("identifier",), "import-user")
    session.set_value(importer.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(importer.key, ("template", "file_id"), "shared")
    session.set_value(importer.key, ("_template_source",), str(source))
    session.set_value(importer.key, ("selected_area",), "0,0,1,1")

    result = save_all(session, config_file, templates_dir)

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


@pytest.mark.parametrize("reverse_users", [False, True])
def test_link_and_referent_accept_independent_imports(tmp_path: Path, reverse_users: bool) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    actual = templates_dir / "actual.png"
    alias = templates_dir / "alias.png"
    actual.write_bytes(make_png(1, 1))
    symlink_to(alias, Path(actual.name))
    alias_source = tmp_path / "alias-source.png"
    actual_source = tmp_path / "actual-source.png"
    alias_image, actual_image = make_png(2, 2), make_png(3, 3)
    alias_source.write_bytes(alias_image)
    actual_source.write_bytes(actual_image)
    session = make_session(file_id="alias", source=alias_source, selected_area=(1, 0, 1, 1))
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "actual-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(second.key, ("template", "file_id"), "actual")
    session.set_value(second.key, ("_template_source",), str(actual_source))
    session.set_value(second.key, ("selected_area",), "2,0,1,1")
    if reverse_users:
        session.users.reverse()
    config_file = tmp_path / "config.json"

    result = save_all(session, config_file, templates_dir)

    assert result.success
    assert alias.is_symlink()
    assert alias.read_bytes() == actual.read_bytes() == make_png(1, 1)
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
    original = make_png(old_width, 1)
    actual.write_bytes(original)
    symlink_to(alias, Path(actual.name))
    source = tmp_path / "source.png"
    replacement = make_png(new_width, 1)
    source.write_bytes(replacement)
    session = make_session(file_id="alias", selected_area=(1, 0, 1, 1))
    alias_key = session.users[0].key
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "actual-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(second.key, ("template", "file_id"), "actual")
    session.set_value(second.key, ("_template_source",), str(source))
    if reverse_users:
        session.users.reverse()
    config_file = tmp_path / "config.json"

    result = save_all(session, config_file, templates_dir)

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
    original = make_png(1, 1)
    actual.write_bytes(original)
    symlink_to(alias, Path(actual.name))
    source = tmp_path / "source.png"
    source.write_bytes(make_png(2, 2))
    session = make_session(file_id="alias", source=source)
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "actual-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(second.key, ("template", "file_id"), "actual")
    session.set_value(second.key, ("selected_area",), "1,0,1,1")
    if reverse_users:
        session.users.reverse()
    config_file = tmp_path / "config.json"

    result = save_all(session, config_file, templates_dir)

    assert [(issue.user_key, issue.path) for issue in result.issues] == [(second.key, ("selected_area",))]
    assert alias.is_symlink()
    assert alias.readlink() == Path(actual.name)
    assert actual.read_bytes() == original
    assert not config_file.exists()


@pytest.mark.parametrize("bad_source", [None, b"not an image"])
def test_invalid_later_source_blocks_all_imports(tmp_path: Path, bad_source: bytes | None) -> None:
    source = tmp_path / "first.png"
    source.write_bytes(make_png())
    session = make_session(file_id="", source=source)
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "second-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    invalid = tmp_path / "invalid.png"
    if bad_source is not None:
        invalid.write_bytes(bad_source)
    session.set_value(second.key, ("_template_source",), str(invalid))
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"

    result = save_all(session, config_file, templates_dir)

    assert [(issue.user_key, issue.path) for issue in result.issues] == [(second.key, ("_template_source",))]
    assert not config_file.exists()
    assert not templates_dir.exists()
