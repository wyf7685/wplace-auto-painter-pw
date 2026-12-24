from pathlib import Path

import pytest

from scripts.release import declaration, git


@pytest.fixture
def release_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(declaration, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(git, "PROJECT_ROOT", tmp_path)
    git.run_git("init")
    git.run_git("config", "user.name", "Release Test")
    git.run_git("config", "user.email", "test@example.org")
    git.run_git("config", "commit.gpgsign", "false")
    git.run_git("config", "tag.gpgsign", "false")
    return tmp_path
