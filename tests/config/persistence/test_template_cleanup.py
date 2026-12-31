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
    users = tmp_path / "users.json"
    assert save_all(session, users, directory).success
    assert orphan.exists()
    config_module.read_users_document(users, startup_templates_dir=directory)
    assert not orphan.exists()
    assert shared.read_bytes() == legacy.read_bytes() == make_png()
    assert nested.is_dir()


def test_cleanup_uses_only_current_users_for_managed_references(tmp_path: Path) -> None:
    legacy = tmp_path / "config.json"
    users = tmp_path / "users.json"
    previous, current, orphan = (tmp_path / f"{uuid4()}.png" for _ in range(3))
    for path in (previous, current, orphan):
        path.write_bytes(make_png())
    assert save_all(make_session(file_id=previous.stem), legacy, tmp_path).success
    assert save_all(make_session(file_id=current.stem), users, tmp_path).success

    original = legacy.read_bytes()
    config_module.read_users_document(users, startup_templates_dir=tmp_path)
    assert current.read_bytes() == make_png()
    assert legacy.read_bytes() == original
    assert not previous.exists()
    assert not orphan.exists()


def test_cleanup_keeps_symlink_and_referenced_target(tmp_path: Path) -> None:
    target = tmp_path / f"{uuid4()}.png"
    target.write_bytes(make_png())
    link = tmp_path / f"{uuid4()}.png"
    symlink_to(link, target)
    users = tmp_path / "users.json"
    assert save_all(make_session(file_id=link.stem), users, tmp_path).success
    config_module.read_users_document(users, startup_templates_dir=tmp_path)
    assert link.is_symlink()
    assert link.read_bytes() == make_png()


def test_headless_startup_prunes_only_managed_images(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "users.json"
    current = tmp_path / f"{uuid4()}.png"
    current.write_bytes(make_png())
    assert save_all(make_session(file_id=current.stem), path, tmp_path).success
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
    assert loaded.users[0].template.file_id == current.stem
    assert current.read_bytes() == make_png()


@pytest.mark.parametrize("missing", [False, True], ids=["unmanaged", "missing"])
def test_startup_does_not_rewrite_or_prune_uncertain_references(tmp_path: Path, missing: bool) -> None:
    path = tmp_path / "users.json"
    source = tmp_path / (f"{uuid4()}.png" if missing else "original.png")
    if not missing:
        source.write_bytes(make_png())
    orphan = tmp_path / f"{uuid4()}.png"
    orphan.write_bytes(make_png())
    config = validate_users(make_session(file_id=source.stem)).config
    assert config is not None
    config.save(path=path)
    original = path.read_bytes()
    images = set(tmp_path.glob("*.png"))

    document = config_module.read_users_document(path, startup_templates_dir=tmp_path)

    assert document == json.loads(original)
    assert path.read_bytes() == original
    assert set(tmp_path.glob("*.png")) == images
    assert all(image.read_bytes() == make_png() for image in images)


@pytest.mark.parametrize("users", [[], [{"template": {"file_id": "invalid"}}]])
def test_startup_keeps_templates_without_valid_users(tmp_path: Path, users: list[object]) -> None:
    path = tmp_path / "users.json"
    path.write_text(json.dumps({"users": users}), encoding="utf-8")
    orphan = tmp_path / f"{uuid4()}.png"
    orphan.write_bytes(make_png())
    config_module.read_users_document(path, startup_templates_dir=tmp_path)
    assert orphan.exists()
