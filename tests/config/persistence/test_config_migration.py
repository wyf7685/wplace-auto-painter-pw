import errno
import json
import os
from pathlib import Path
from uuid import UUID

import pytest

import app.config.migration as migration
import app.config.model as config_module
from app.config import UsersConfig
from app.gui.config.persistence import SaveRequest, save_session
from app.gui.config.validation import validate_users
from tests.config.persistence.helpers import make_png, make_session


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
    config = validate_users(make_session(file_id="old")).config
    assert config is not None
    config.save(path=legacy)
    settings.write_text("{}", encoding="utf-8")
    assert not config_module.migration_complete()
    users.write_bytes(legacy.read_bytes())
    (tmp_path / "old.png").write_bytes(make_png())
    assert not config_module.migration_complete()
    assert users.read_bytes() == legacy.read_bytes()
    config_module.read_users_document(users, tmp_path)
    assert config_module.migration_complete()
    users.write_text("{", encoding="utf-8")
    assert not config_module.migration_complete()


def test_legacy_migration_preserves_shared_reference(tmp_path: Path) -> None:
    data = make_png()
    source = tmp_path / "123e4567-e89b-12d3-a456-426614174000.png"
    source.write_bytes(data)
    path = tmp_path / "config.json"
    config = validate_users(make_session(file_id=source.stem)).config
    assert config is not None
    config.users.append(config.users[0].model_copy(update={"identifier": "second"}))
    config.save(path=path)
    document = config_module.read_users_document(path, tmp_path)
    first, second = document["users"]
    file_id = first["template"]["file_id"]
    assert UUID(file_id).version == 4
    assert second["template"]["file_id"] == file_id
    assert (tmp_path / f"{file_id}.png").read_bytes() == source.read_bytes() == data


def test_shared_template_retries_as_one_group_after_transient_read_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "users.json"
    source = tmp_path / "old.png"
    source.write_bytes(make_png())
    config = validate_users(make_session(file_id="old")).config
    assert config is not None
    config.users.append(config.users[0].model_copy(update={"identifier": "second"}))
    config.save(path=path)
    read_image = migration.read_image
    first = True

    def read_once_unlocked(image: Path) -> bytes:
        nonlocal first
        if first:
            first = False
            raise PermissionError("temporarily locked")
        return read_image(image)

    monkeypatch.setattr(migration, "read_image", read_once_unlocked)
    for attempt in range(3):
        config_module.read_users_document(path, tmp_path, startup=True)
        a, b = UsersConfig.model_validate_json(path.read_bytes()).users
        assert a.template.file_id == b.template.file_id
        if attempt == 0:
            assert a.template.file_id == "old"
        else:
            assert UUID(a.template.file_id).version == 4
            assert (tmp_path / f"{a.template.file_id}.png").read_bytes() == source.read_bytes()
    assert len(list(tmp_path.glob("*.png"))) == 2


@pytest.mark.parametrize("with_images", [True, False])
def test_migrate_shared_legacy_images_preserves_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_images: bool
) -> None:
    directory = tmp_path / "images"
    directory.mkdir()
    data = make_png()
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


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS])
def test_migration_failure_keeps_original_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    config = tmp_path / "config.json"
    legacy = tmp_path / "old.png"
    legacy.write_bytes(make_png())
    validated = validate_users(make_session(file_id="old")).config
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
    import app.config.storage as storage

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


def test_large_legacy_template_can_migrate_and_start(tmp_path: Path) -> None:
    users = tmp_path / "users.json"
    session = make_session(file_id="legacy")
    config = validate_users(session).config
    assert config is not None
    config.save(path=users)
    source = tmp_path / "legacy.png"
    source.write_bytes(make_png())
    with source.open("ab") as stream:
        stream.truncate(32 * 1024 * 1024 + 1)
    document = config_module.read_users_document(users, tmp_path)
    migrated = config_module.UsersConfig.model_validate(document)
    file_id = migrated.users[0].template.file_id
    assert file_id != "legacy"
    assert (tmp_path / f"{file_id}.png").stat().st_size == source.stat().st_size
    session = make_session(file_id=file_id)
    result = save_session(
        session.snapshot(),
        request=SaveRequest.resolve(session, "start"),
        global_file=tmp_path / "global.json",
        users_file=users,
        templates_dir=tmp_path,
    )
    assert result.success, result.error
