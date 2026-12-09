import binascii
import json
import os
import struct
import zlib
from pathlib import Path

import pytest

import app.config as config_module
import app.gui.config.persistence as persistence_module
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


def test_save_imports_template_atomically_and_derives_blank_file_id(tmp_path: Path) -> None:
    source = tmp_path / "new-template.png"
    image = _png()
    source.write_bytes(image)
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"
    session = _session(file_id="", source=source, selected_area=(1, 1, 4, 5))
    snapshot = session.snapshot()

    result = save_session(snapshot, config_file=config_file, templates_dir=templates_dir)

    assert result.success
    assert Config._cache is not None
    assert snapshot.users[0].fields[("template", "file_id")] == "new-template"
    assert session.users[0].fields[("template", "file_id")] == ""
    assert (templates_dir / "new-template.png").read_bytes() == image
    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert saved["users"][0]["template"]["file_id"] == "new-template"
    assert saved["users"][0]["selected_area"] == [1, 1, 4, 5]
    assert sorted(path.name for path in templates_dir.iterdir()) == ["new-template.png"]


def test_existing_template_image_is_decoded_before_save(tmp_path: Path) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "existing.png"
    target.write_bytes(b"not an image")
    config_file = tmp_path / "config.json"

    result = _save(_session(file_id="existing"), config_file, templates_dir)

    assert not result.success
    assert result.issues[0].path == ("template", "file_id")
    assert target.read_bytes() == b"not an image"
    assert not config_file.exists()


def test_missing_existing_template_error_keeps_user_key(tmp_path: Path) -> None:
    session = _session(file_id="missing")
    result = _save(session, tmp_path / "config.json", tmp_path / "templates")

    assert not result.success
    assert result.issues[0].user_key == session.users[0].key
    assert result.issues[0].path == ("template", "file_id")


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


def test_config_replace_failure_restores_overwritten_template_and_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "new.png"
    source.write_bytes(_png(color=(1, 2, 3, 255)))
    config_file = tmp_path / "config.json"
    config_file.write_bytes(b"old config")
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "shared.png"
    original_image = b"original bytes"
    target.write_bytes(original_image)
    cached = object()
    monkeypatch.setattr(Config, "_cache", cached)
    replace = config_module.os.replace

    def fail_config_replace(source_path: str | Path, destination: str | Path) -> None:
        if Path(destination) == config_file:
            raise OSError("config replace blocked")
        replace(source_path, destination)

    monkeypatch.setattr(config_module.os, "replace", fail_config_replace)
    result = _save(_session(file_id="shared", source=source), config_file, templates_dir)

    assert not result.success
    assert result.error is not None
    assert "config replace blocked" in result.error
    assert target.read_bytes() == original_image
    assert config_file.read_bytes() == b"old config"
    assert Config._cache is cached
    assert not any(path.name.startswith(".config.json.") for path in tmp_path.iterdir())
    assert sorted(path.name for path in templates_dir.iterdir()) == ["shared.png"]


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


def test_template_replace_failure_after_replacement_rolls_back_original(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "new.png"
    source.write_bytes(_png(color=(9, 8, 7, 255)))
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "shared.png"
    original_image = b"old template bytes"
    target.write_bytes(original_image)
    config_file = tmp_path / "config.json"
    replace = config_module.os.replace
    failed = False

    def fail_after_first_template_replace(source_path: str | Path, destination: str | Path) -> None:
        nonlocal failed
        replace(source_path, destination)
        if Path(destination) == target and not failed:
            failed = True
            raise OSError("template replacement reported failure")

    monkeypatch.setattr(config_module.os, "replace", fail_after_first_template_replace)
    result = _save(_session(file_id="shared", source=source), config_file, templates_dir)

    assert not result.success
    assert target.read_bytes() == original_image
    assert not config_file.exists()
    assert sorted(path.name for path in templates_dir.iterdir()) == ["shared.png"]


def test_conflicting_import_sources_for_shared_id_are_rejected(tmp_path: Path) -> None:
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

    assert not result.success
    assert any(issue.path == ("_template_source",) for issue in result.issues)
    assert not config_file.exists()
    assert not templates_dir.exists()


@pytest.mark.parametrize("file_id", ["../escape", r"..\escape"])
def test_template_file_id_cannot_traverse_directories(tmp_path: Path, file_id: str) -> None:
    source = tmp_path / "source.png"
    source.write_bytes(_png())
    config_file = tmp_path / "config.json"
    templates_dir = tmp_path / "templates"

    result = _save(_session(file_id=file_id, source=source), config_file, templates_dir)

    assert not result.success
    assert result.issues[0].path == ("template", "file_id")
    assert not config_file.exists()
    assert not templates_dir.exists()
    assert not (tmp_path / "escape.png").exists()


def test_rollback_failure_is_reported_and_preserves_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "new.png"
    replacement_image = _png(color=(20, 30, 40, 255))
    source.write_bytes(replacement_image)
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "shared.png"
    original_image = b"original bytes"
    target.write_bytes(original_image)
    replace = config_module.os.replace
    target_replace_calls = 0

    def fail_template_and_rollback(source_path: str | Path, destination: str | Path) -> None:
        nonlocal target_replace_calls
        if Path(destination) == target:
            target_replace_calls += 1
            if target_replace_calls == 1:
                replace(source_path, destination)
                raise OSError("replacement applied but reported failure")
            raise OSError("rollback refused")
        replace(source_path, destination)

    monkeypatch.setattr(config_module.os, "replace", fail_template_and_rollback)
    result = _save(_session(file_id="shared", source=source), tmp_path / "config.json", templates_dir)

    backups = [path for path in templates_dir.iterdir() if path.suffix == ".backup"]
    assert not result.success
    assert result.error is not None
    assert "rollback refused" in result.error
    assert backups
    assert str(backups[0]) in result.error
    assert target.read_bytes() == replacement_image


@pytest.mark.skipif(os.name != "nt", reason="Windows paths are case-insensitive")
def test_case_aliases_share_import_conflict_namespace(tmp_path: Path) -> None:
    first_source = tmp_path / "first.png"
    second_source = tmp_path / "second.png"
    first_source.write_bytes(_png(color=(1, 1, 1, 255)))
    second_source.write_bytes(_png(color=(2, 2, 2, 255)))
    session = _session(file_id="Foo", source=first_source, identifier="first-user")
    second = session.add_user()
    session.set_value(second.key, ("identifier",), "second-user")
    session.set_value(second.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(second.key, ("template", "file_id"), "foo")
    session.set_value(second.key, ("_template_source",), str(second_source))
    templates_dir = tmp_path / "templates"

    result = _save(session, tmp_path / "config.json", templates_dir)

    assert not result.success
    assert any(issue.path == ("_template_source",) for issue in result.issues)
    assert session.users[0].fields[("template", "file_id")] == "Foo"
    assert session.users[1].fields[("template", "file_id")] == "foo"
    assert not templates_dir.exists()


def test_schema_export_is_scoped_to_normal_config_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exports: list[bool] = []
    monkeypatch.setattr(persistence_module, "export_config_schema", lambda: exports.append(True))

    custom_source = tmp_path / "custom.png"
    custom_source.write_bytes(_png())
    custom_config = tmp_path / "custom-config.json"
    custom_result = _save(
        _session(file_id="custom", source=custom_source),
        custom_config,
        tmp_path / "custom-templates",
    )
    assert custom_result.success
    assert not exports

    app_source = tmp_path / "app.png"
    app_source.write_bytes(_png(color=(20, 30, 40, 255)))
    app_config = tmp_path / "app-config.json"
    monkeypatch.setattr(persistence_module, "CONFIG_FILE", app_config)
    app_result = _save(
        _session(file_id="app", source=app_source),
        app_config,
        tmp_path / "app-templates",
    )

    assert app_result.success
    assert exports == [True]


@pytest.mark.parametrize("selection_x", [1, 2])
def test_shared_template_uses_later_import_for_each_users_selection(tmp_path: Path, selection_x: int) -> None:
    source = tmp_path / "source.png"
    image = _png(2, 2)
    source.write_bytes(image)
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "shared.png"
    original = b"invalid old image"
    target.write_bytes(original)
    config_file = tmp_path / "config.json"
    session = _session(file_id="shared", selected_area=(selection_x, 0, 1, 1))
    importer = session.add_user()
    session.set_value(importer.key, ("identifier",), "import-user")
    session.set_value(importer.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(importer.key, ("template", "file_id"), "shared")
    session.set_value(importer.key, ("_template_source",), str(source))
    session.set_value(importer.key, ("selected_area",), "0,0,1,1")

    result = _save(session, config_file, templates_dir)

    if selection_x == 1:
        assert result.success
        assert target.read_bytes() == image
        saved = json.loads(config_file.read_text("utf-8"))
        assert [user["selected_area"] for user in saved["users"]] == [[1, 0, 1, 1], [0, 0, 1, 1]]
    else:
        assert not result.success
        assert [(issue.user_key, issue.path) for issue in result.issues] == [(session.users[0].key, ("selected_area",))]
        assert target.read_bytes() == original
        assert not config_file.exists()
    assert sorted(path.name for path in templates_dir.iterdir()) == ["shared.png"]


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
    second_target = templates_dir / "second.png"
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
    replace = config_module.os.replace

    def fail_second_install(source_path: str | Path, destination: str | Path) -> None:
        if Path(destination) == second_target and Path(source_path).suffix == ".stage":
            if replace_before_failure:
                replace(source_path, destination)
            raise OSError("second template replacement failed")
        replace(source_path, destination)

    monkeypatch.setattr(config_module.os, "replace", fail_second_install)

    result = _save(session, config_file, templates_dir)

    assert not result.success
    assert result.issues[0].user_key == second.key
    assert result.issues[0].path == ("template", "file_id")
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
    assert not alias.is_symlink()
    assert alias.read_bytes() == alias_image
    assert actual.read_bytes() == actual_image
    saved = json.loads(config_file.read_text("utf-8"))
    assert {user["template"]["file_id"]: user["selected_area"] for user in saved["users"]} == {
        "alias": [1, 0, 1, 1],
        "actual": [2, 0, 1, 1],
    }
    assert sorted(path.name for path in templates_dir.iterdir()) == ["actual.png", "alias.png"]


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


@pytest.mark.parametrize("entry_kind", ["file", "symlink", "dangling_symlink"])
@pytest.mark.parametrize(
    ("failure_phase", "after_effect"),
    [("backup", False), ("backup", True), ("install", False), ("install", True), ("config", False)],
)
def test_failed_save_restores_original_directory_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry_kind: str,
    failure_phase: str,
    after_effect: bool,
) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "shared.png"
    referent = tmp_path / "original.png"
    original = _png(1, 1)
    link_target = Path("..") / referent.name
    if entry_kind == "file":
        target.write_bytes(original)
    else:
        if entry_kind == "symlink":
            referent.write_bytes(original)
        _symlink_to(target, link_target)
    source = tmp_path / "source.png"
    source.write_bytes(_png(2, 2))
    session = _session(file_id="shared", source=source)
    cached = validate_session(session).config
    assert cached is not None
    monkeypatch.setattr(Config, "_cache", cached)
    config_file = tmp_path / "config.json"
    config_file.write_bytes(b"old config")
    replace = config_module.os.replace

    def fail_operation(source_path: str | Path, destination: str | Path) -> None:
        source_path, destination = Path(source_path), Path(destination)
        should_fail = (
            (failure_phase == "backup" and source_path == target and destination.suffix == ".backup")
            or (failure_phase == "install" and source_path.suffix == ".stage" and destination == target)
            or (failure_phase == "config" and destination == config_file)
        )
        if should_fail:
            if after_effect:
                replace(source_path, destination)
            raise OSError(f"{failure_phase} operation failed")
        replace(source_path, destination)

    monkeypatch.setattr(config_module.os, "replace", fail_operation)

    result = _save(session, config_file, templates_dir)

    assert not result.success
    assert f"{failure_phase} operation failed" in result.issues[0].message
    if entry_kind == "file":
        assert not target.is_symlink()
        assert target.read_bytes() == original
    else:
        assert target.is_symlink()
        assert target.readlink() == link_target
        if entry_kind == "symlink":
            assert referent.read_bytes() == original
        else:
            assert not referent.exists()
            assert not target.exists()
    assert config_file.read_bytes() == b"old config"
    assert Config._cache is cached
    assert sorted(path.name for path in templates_dir.iterdir()) == ["shared.png"]


@pytest.mark.parametrize("dangling", [False, True])
def test_failed_link_restore_preserves_original_link_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dangling: bool
) -> None:
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    target = templates_dir / "shared.png"
    referent = tmp_path / "original.png"
    original = _png(1, 1)
    if not dangling:
        referent.write_bytes(original)
    link_target = Path("..") / referent.name
    _symlink_to(target, link_target)
    source = tmp_path / "source.png"
    replacement = _png(2, 2)
    source.write_bytes(replacement)
    session = _session(file_id="shared", source=source)
    cached = validate_session(session).config
    assert cached is not None
    monkeypatch.setattr(Config, "_cache", cached)
    config_file = tmp_path / "config.json"
    config_file.write_bytes(b"old config")
    replace = config_module.os.replace

    def fail_commit_and_restore(source_path: str | Path, destination: str | Path) -> None:
        if Path(destination) == config_file:
            raise OSError("config commit refused")
        if Path(source_path).suffix == ".backup" and Path(destination) == target:
            raise OSError("link restoration refused")
        replace(source_path, destination)

    monkeypatch.setattr(config_module.os, "replace", fail_commit_and_restore)

    result = _save(session, config_file, templates_dir)

    assert not result.success
    assert "link restoration refused" in result.issues[0].message
    backups = [path for path in templates_dir.iterdir() if path.suffix == ".backup"]
    assert len(backups) == 1
    assert backups[0].is_symlink()
    assert backups[0].readlink() == link_target
    assert str(backups[0]) in result.issues[0].message
    assert not target.is_symlink()
    assert target.read_bytes() == replacement
    if not dangling:
        assert referent.read_bytes() == original
    else:
        assert not referent.exists()
    assert config_file.read_bytes() == b"old config"
    assert Config._cache is cached


def test_import_does_not_move_existing_template_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    templates_dir = tmp_path / "templates"
    target = templates_dir / "shared.png"
    target.mkdir(parents=True)
    marker = target / "user-file"
    marker.write_bytes(b"keep")
    source = tmp_path / "source.png"
    source.write_bytes(_png())
    config_file = tmp_path / "config.json"

    session = _session(file_id="shared", source=source)
    cached = validate_session(session).config
    assert cached is not None
    monkeypatch.setattr(Config, "_cache", cached)

    result = _save(session, config_file, templates_dir)

    assert not result.success
    assert target.is_dir()
    assert marker.read_bytes() == b"keep"
    assert not config_file.exists()
    assert sorted(path.name for path in templates_dir.iterdir()) == ["shared.png"]
