from collections.abc import Iterator
from pathlib import Path

import pytest

from app import const
from app.i18n import lang
from app.log import get_log_level, logger
lazy from app.config import GlobalConfig, UsersConfig

logger.remove()


@pytest.fixture(scope="session", autouse=True)
def initialize_language() -> None:
    lang.set_language(None)


@pytest.fixture
def _isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(const, "GLOBAL_CONFIG_FILE", tmp_path / const.GLOBAL_CONFIG_FILE.name)
    monkeypatch.setattr(const, "USERS_CONFIG_FILE", tmp_path / const.USERS_CONFIG_FILE.name)
    monkeypatch.setattr(const, "GLOBAL_SCHEMA_FILE", tmp_path / const.GLOBAL_SCHEMA_FILE.name)
    monkeypatch.setattr(const, "USERS_SCHEMA_FILE", tmp_path / const.USERS_SCHEMA_FILE.name)
    monkeypatch.setattr(const, "TEMPLATES_DIR", tmp_path / const.TEMPLATES_DIR.name)
    monkeypatch.setattr(GlobalConfig, "_cache", None)
    monkeypatch.setattr(UsersConfig, "_cache", None)
    get_log_level.cache_clear()
    try:
        yield
    finally:
        get_log_level.cache_clear()


@pytest.fixture
def template_dir(_isolated_config: None) -> Path:
    const.TEMPLATES_DIR.mkdir()
    return const.TEMPLATES_DIR
