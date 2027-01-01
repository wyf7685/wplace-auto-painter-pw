import json
from pathlib import Path
from uuid import uuid4

import pytest

from app import const
from app.config import load_runtime_config, read_users_document
from app.gui.config.validation import validate_users
from tests.config.persistence.helpers import make_png, make_session, save_all, symlink_to


def test_cleanup_preserves_shared_templates_and_unmanaged_entries(template_dir: Path) -> None:
    shared = template_dir / f"{uuid4()}.png"
    legacy = template_dir / "original.png"
    orphan = template_dir / f"{uuid4()}.png"
    nested = template_dir / f"{uuid4()}.png"
    nested.mkdir()
    for path in (shared, legacy, orphan):
        path.write_bytes(make_png())
    session = make_session(file_id=shared.stem, source=legacy)
    second = session.add_user()
    session.set_value(second.key, ("credentials", "token"), "test")
    session.set_value(second.key, ("template", "file_id"), shared.stem)
    assert save_all(session).success
    assert orphan.exists()
    read_users_document(startup=True)
    assert not orphan.exists()
    assert shared.read_bytes() == legacy.read_bytes() == make_png()
    assert nested.is_dir()


def test_cleanup_uses_only_current_users_for_managed_references(tmp_path: Path, template_dir: Path) -> None:
    legacy = tmp_path / "config.json"
    previous, current, orphan = (template_dir / f"{uuid4()}.png" for _ in range(3))
    for path in (previous, current, orphan):
        path.write_bytes(make_png())
    assert save_all(make_session(file_id=previous.stem)).success
    const.USERS_CONFIG_FILE.rename(legacy)
    assert save_all(make_session(file_id=current.stem)).success

    original = legacy.read_bytes()
    read_users_document(startup=True)
    assert current.read_bytes() == make_png()
    assert legacy.read_bytes() == original
    assert not previous.exists()
    assert not orphan.exists()


def test_cleanup_keeps_symlink_and_referenced_target(template_dir: Path) -> None:
    target = template_dir / f"{uuid4()}.png"
    target.write_bytes(make_png())
    link = template_dir / f"{uuid4()}.png"
    symlink_to(link, target)
    assert save_all(make_session(file_id=link.stem)).success
    read_users_document(startup=True)
    assert link.is_symlink()
    assert link.read_bytes() == make_png()


def test_headless_startup_prunes_only_managed_images(template_dir: Path) -> None:
    current = template_dir / f"{uuid4()}.png"
    current.write_bytes(make_png())
    assert save_all(make_session(file_id=current.stem)).success
    unmanaged = template_dir / "123e4567-e89b-12d3-a456-426614174000.png"
    unmanaged.write_bytes(make_png())
    orphan = template_dir / f"{uuid4()}.png"
    orphan.write_bytes(make_png())
    loaded = load_runtime_config(startup=True)
    assert not orphan.exists()
    assert unmanaged.read_bytes() == make_png()
    assert loaded.users[0].template.file_id == current.stem
    assert current.read_bytes() == make_png()


@pytest.mark.parametrize("missing", [False, True], ids=["unmanaged", "missing"])
def test_startup_does_not_rewrite_or_prune_uncertain_references(template_dir: Path, missing: bool) -> None:
    source = template_dir / (f"{uuid4()}.png" if missing else "original.png")
    if not missing:
        source.write_bytes(make_png())
    orphan = template_dir / f"{uuid4()}.png"
    orphan.write_bytes(make_png())
    config = validate_users(make_session(file_id=source.stem)).config
    assert config is not None
    config.save()
    original = const.USERS_CONFIG_FILE.read_bytes()
    images = set(template_dir.glob("*.png"))

    document = read_users_document(startup=True)

    assert document == json.loads(original)
    assert const.USERS_CONFIG_FILE.read_bytes() == original
    assert set(template_dir.glob("*.png")) == images
    assert all(image.read_bytes() == make_png() for image in images)


@pytest.mark.parametrize("users", [[], [{"template": {"file_id": "invalid"}}]])
def test_startup_keeps_templates_without_valid_users(template_dir: Path, users: list[object]) -> None:
    const.USERS_CONFIG_FILE.write_text(json.dumps({"users": users}), encoding="utf-8")
    orphan = template_dir / f"{uuid4()}.png"
    orphan.write_bytes(make_png())
    read_users_document(startup=True)
    assert orphan.exists()
