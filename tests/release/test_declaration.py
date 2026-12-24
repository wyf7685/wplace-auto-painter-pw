from pathlib import Path

import pytest

from app.version import UPDATER_PROTOCOL
from scripts.release import __main__ as cli
from scripts.release import declaration as declarations

from .helpers import project_source


@pytest.mark.parametrize(
    ("version", "minimum", "protocol"),
    [
        ("0.3.0", "0.2.0", 2),
        ("0.3.10", "0.2.0", 2),
        ("0.3.0", "0.2.1", 1),
        ("0.4.0", "0.2.0", 1),
        ("0.4.0", "0.3.0", 1),
        ("0.4.0", "0.2.9", 2),
        ("0.3.0", "0.3.1", 2),
        ("0.3.0", "0.2", 1),
        ("0.3.0rc1", "0.2.0", 1),
        ("0.3.0", "0.2.0", 0),
        ("0.3.0", "0.2.0", UPDATER_PROTOCOL + 1),
    ],
)
def test_invalid_upgrade_declarations(version: str, minimum: str, protocol: int) -> None:
    with pytest.raises(ValueError, match="UpdateDeclaration"):
        declarations.parse_declaration(project_source(version, minimum, protocol))


@pytest.mark.parametrize(
    ("source", "version", "error"),
    [
        (project_source("0.3.4", "0.1.0", 1), "0.3.4", "min_upgrade_version"),
        (project_source("0.4.0", "0.4.0", 2), "0.4.0", "min_upgrade_version"),
        (project_source("0.3.4", "0.2.0", 1) + 'version = "0.4.0"', "0.3.4", "Unknown .*version"),
    ],
)
def test_current_rules_do_not_reject_historical_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, version: str, error: str
) -> None:
    monkeypatch.setattr(declarations, "PROJECT_ROOT", tmp_path)
    (tmp_path / "pyproject.toml").write_text(source, encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        declarations.read_declaration()
    historical = declarations.parse_declaration(source)
    assert historical is not None
    assert historical.version == version


@pytest.mark.parametrize(("version", "minimum", "protocol"), [("0.3.0", "0.2.0", 1), ("0.4.0", "0.3.0", 2)])
def test_current_migration_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, minimum: str, protocol: int
) -> None:
    monkeypatch.setattr(declarations, "PROJECT_ROOT", tmp_path)
    (tmp_path / "pyproject.toml").write_text(project_source(version, minimum, protocol), encoding="utf-8")
    assert declarations.read_required_updater_protocol() == protocol


def test_check_declaration_reports_missing_minimum(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(declarations, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["scripts.release", "check-declaration"])
    source = '[project]\nversion = "0.3.0"\n[tool.wplace.update]\nrequired_updater_protocol = 1\n'
    (tmp_path / "pyproject.toml").write_text(source, encoding="utf-8")
    with pytest.raises(SystemExit, match="min_upgrade_version"):
        cli.main()


def test_current_project_requires_explicit_protocol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(declarations, "PROJECT_ROOT", tmp_path)
    source = '[project]\nversion = "0.3.0"\n'
    project = tmp_path / "pyproject.toml"
    project.write_text(source, encoding="utf-8")
    with pytest.raises(ValueError, match=r"tool\.wplace\.update"):
        declarations.read_required_updater_protocol()
    source += '[tool.wplace.update]\nmin_upgrade_version = "0.2.0"\n'
    for extra in ("", "required_updater_protocol = true"):
        project.write_text(source + extra, encoding="utf-8")
        with pytest.raises(ValueError, match="required_updater_protocol"):
            declarations.read_required_updater_protocol()
