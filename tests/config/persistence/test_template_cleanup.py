import json
from pathlib import Path
from uuid import uuid4

import pytest

import app.config.model as config_module
from app.config import UsersConfig
from app.gui.config.validation import validate_users
from tests.config.persistence.helpers import make_png, make_session, save_all, symlink_to


def test_cleanup_preserves_shared_templates_and_unmanaged_entries(tmp_path: Path) -> None:
    directory = tmp_path / "templates"
    directory.mkdir()
    shared = directory / f"{uuid4()}.png"
    legacy = directory / "original.png"
    orphan = directory / f"{uuid4()}.png"
    nested = directory / f"{uuid4()}.png"
    nested.mkdir()
    for path in (shared, legacy, orphan):
        path.write_bytes(make_png())
    session = make_session(file_id=shared.stem, source=legacy)
    second = session.add_user()
    session.set_value(second.key, ("credentials", "token"), "test")
    session.set_value(second.key, ("template", "file_id"), shared.stem)
    assert save_all(session, tmp_path / "config.json", directory).success
    assert orphan.exists()
    config_module.read_users_document(tmp_path / "config.json", directory, startup=True)
    assert not orphan.exists()
    assert shared.read_bytes() == legacy.read_bytes() == make_png()
    assert nested.is_dir()


def test_cleanup_preserves_templates_referenced_only_by_legacy_config(tmp_path: Path) -> None:
    legacy = tmp_path / "config.json"
    users = tmp_path / "users.json"
    previous, current, orphan = (tmp_path / f"{uuid4()}.png" for _ in range(3))
    for path in (previous, current, orphan):
        path.write_bytes(make_png())
    assert save_all(make_session(file_id=previous.stem), legacy, tmp_path).success
    assert save_all(make_session(file_id=current.stem), users, tmp_path).success

    config_module.read_users_document(users, tmp_path, startup=True)
    assert previous.read_bytes() == current.read_bytes() == make_png()
    assert not orphan.exists()


def test_cleanup_keeps_symlink_and_referenced_target(tmp_path: Path) -> None:
    target = tmp_path / f"{uuid4()}.png"
    target.write_bytes(make_png())
    link = tmp_path / f"{uuid4()}.png"
    symlink_to(link, target)
    assert save_all(make_session(file_id=link.stem), tmp_path / "config.json", tmp_path).success
    config_module.read_users_document(tmp_path / "config.json", tmp_path, startup=True)
    assert link.is_symlink()
    assert link.read_bytes() == make_png()


def test_headless_startup_prunes_after_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "config.json"
    config = validate_users(make_session(file_id="legacy")).config
    assert config is not None
    config.save(path=path)
    (tmp_path / "legacy.png").write_bytes(make_png())
    unmanaged = tmp_path / "123e4567-e89b-12d3-a456-426614174000.png"
    unmanaged.write_bytes(make_png())
    orphan = tmp_path / f"{uuid4()}.png"
    orphan.write_bytes(make_png())
    monkeypatch.setattr(config_module, "GLOBAL_CONFIG_FILE", tmp_path / "global.json")
    monkeypatch.setattr(config_module, "USERS_CONFIG_FILE", path)
    monkeypatch.setattr(config_module, "TEMPLATES_DIR", tmp_path)
    monkeypatch.setattr(UsersConfig, "_cache", None)
    loaded = config_module.load_runtime_config(startup=True)
    assert not orphan.exists()
    assert unmanaged.read_bytes() == make_png()
    assert (tmp_path / f"{loaded.users[0].template.file_id}.png").read_bytes() == make_png()


@pytest.mark.parametrize("users", [[], [{"template": {"file_id": "invalid"}}]])
def test_startup_keeps_templates_without_valid_users(tmp_path: Path, users: list[object]) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"users": users}), encoding="utf-8")
    orphan = tmp_path / f"{uuid4()}.png"
    orphan.write_bytes(make_png())
    config_module.read_users_document(path, tmp_path, startup=True)
    assert orphan.exists()
