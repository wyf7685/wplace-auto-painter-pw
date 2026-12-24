import hashlib
import subprocess
import time
from pathlib import Path

import pytest

from app.update.container import (
    FileEntry,
    UpdateDataIndex,
)
from app.update.errors import IncrementalErrorCode, UpdateErrorCode
from app.update.model import (
    UPDATE_DATA_NAME,
    DigestSpec,
    UpdateDataSpec,
    UpdateManifest,
)
from scripts.release import compatibility, history
from scripts.release import declaration as declarations
from scripts.release import git as git_tools
from scripts.release.baselines import collect_update_data_baselines

from .helpers import make_baseline_index, make_manifest


@pytest.mark.parametrize("source", ["tool = false", "[tool]\nwplace = false", "project = false\n[tool.wplace.update]"])
def test_invalid_history_tables_do_not_block_older_releases(monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    current = declarations.UpdateDeclaration(version="0.3.5", min_upgrade_version="0.2.0", required_updater_protocol=1)
    seen: list[str] = []

    def git(*args: str, **_kwargs: object) -> str:
        if args[0] == "tag":
            return "v0.3.4\nv0.3.3"
        if "v0.3.4" in args[1]:
            return source
        return (
            '[project]\nversion="0.3.3"\n[tool.wplace.update]\nmin_upgrade_version="0.2.0"\nrequired_updater_protocol=1'
        )

    def read(tag: str, _: declarations.UpdateDeclaration) -> None:
        seen.append(tag)

    monkeypatch.setattr(git_tools, "run_git", git)
    monkeypatch.setattr(history, "read_eligible_release", read)
    assert collect_update_data_baselines(current) == []
    assert seen == ["v0.3.3"]


def test_baseline_scanner_marks_only_previous_actual_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del tmp_path
    current = declarations.UpdateDeclaration(version="0.3.5", min_upgrade_version="0.2.0", required_updater_protocol=1)
    versions = ["v0.3.4", "v0.3.3"]

    def fake_run_git(*arguments: str, **_kwargs: object) -> str:
        if arguments[0] == "tag":
            return "\n".join([*versions, "v0.3.5"])
        if arguments[0] == "show":
            return arguments[1].split(":")[0].removeprefix("refs/tags/")
        raise AssertionError(arguments)

    def fake_parse(source: str) -> declarations.UpdateDeclaration:
        version = source.removeprefix("v")
        return declarations.UpdateDeclaration(version=version, min_upgrade_version="0.2.0", required_updater_protocol=1)

    index = make_baseline_index(
        "0.3.4",
        "b" * 40,
        {"linux-x86_64": {"package-manifest.json": FileEntry(path="package-manifest.json", size=1, sha256="c" * 64)}},
        frozenset(),
    )
    spec = UpdateDataSpec(
        name=UPDATE_DATA_NAME,
        format=1,
        size=200,
        sha256="d" * 64,
        index=DigestSpec(size=100, sha256="e" * 64),
    )
    manifests: dict[str, UpdateManifest] = {
        "v0.3.4": make_manifest("0.3.4", "b" * 40),
        "v0.3.3": make_manifest("0.3.3", "e" * 40, spec),
    }
    release_metadata: dict[str, dict[str, object]] = {
        "v0.3.4": {},
        "v0.3.3": {
            "assets": [
                {
                    "name": UPDATE_DATA_NAME,
                    "state": "uploaded",
                    "size": spec.size,
                    "digest": f"sha256:{spec.sha256}",
                }
            ]
        },
    }
    fetched: list[str] = []

    def fake_read(tag: str, _candidate: declarations.UpdateDeclaration) -> tuple[dict[str, object], UpdateManifest]:
        return release_metadata[tag], manifests[tag]

    def fake_fetch(tag: str, manifest: UpdateManifest) -> UpdateDataIndex:
        fetched.append(tag)
        return index.model_copy(update={"version": manifest.version, "commit": manifest.commit})

    monkeypatch.setattr(git_tools, "run_git", fake_run_git)
    monkeypatch.setattr(declarations, "parse_declaration", fake_parse)
    monkeypatch.setattr(history, "read_eligible_release", fake_read)
    monkeypatch.setattr(history, "fetch_update_data_index", fake_fetch)

    baselines = collect_update_data_baselines(current)
    assert fetched == ["v0.3.3"]
    assert [baseline.index.version for baseline in baselines] == ["0.3.3"]
    assert baselines[0].previous is False

    manifests["v0.3.4"] = make_manifest("0.3.4", "b" * 40, spec)
    release_metadata["v0.3.4"] = release_metadata["v0.3.3"]
    baselines = collect_update_data_baselines(current)
    assert [baseline.index.version for baseline in baselines] == ["0.3.4", "0.3.3"]
    assert [baseline.previous for baseline in baselines] == [True, False]


@pytest.mark.parametrize("command", ["tag", "show"])
@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("git", 30), OSError("unavailable")])
def test_required_bridge_scan_propagates_git_errors(
    monkeypatch: pytest.MonkeyPatch, command: str, error: Exception
) -> None:
    current = declarations.UpdateDeclaration(version="0.4.0", min_upgrade_version="0.3.0", required_updater_protocol=2)

    def fake_run_git(*arguments: str, **_kwargs: object) -> str:
        if arguments[0] == command:
            raise error
        assert arguments[0] == "tag"
        return "v0.3.4"

    monkeypatch.setattr(git_tools, "run_git", fake_run_git)
    with pytest.raises(type(error)):
        compatibility.compatible_releases(current)
    assert collect_update_data_baselines(current) == []


@pytest.mark.parametrize(
    "failure",
    ["timeout", "io", "git_error", "unsupported", "metadata", "metadata_error", "update_error", "digest", "index"],
)
def test_missing_previous_index_is_not_transferred(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    current = declarations.UpdateDeclaration(version="0.3.5", min_upgrade_version="0.2.0", required_updater_protocol=1)
    versions = ["v0.3.4", "v0.3.3"]
    git_calls: list[tuple[str, ...]] = []

    def fake_run_git(*arguments: str, **_kwargs: object) -> str:
        git_calls.append(arguments)
        if arguments[0] == "tag":
            return "\n".join([*versions, "v0.3.5"])
        if arguments[0] == "show":
            if arguments[1] == "refs/tags/v0.3.4:pyproject.toml":
                if failure == "timeout":
                    raise subprocess.TimeoutExpired("git", 30)
                if failure == "io":
                    raise OSError("unavailable")
                if failure == "git_error":
                    raise subprocess.CalledProcessError(1, "git")
            return arguments[1].split(":")[0].removeprefix("refs/tags/")
        raise AssertionError(arguments)

    def fake_parse(source: str) -> declarations.UpdateDeclaration:
        version = source.removeprefix("v")
        return declarations.UpdateDeclaration(version=version, min_upgrade_version="0.2.0", required_updater_protocol=1)

    spec = UpdateDataSpec(
        name=UPDATE_DATA_NAME,
        format=1,
        size=200,
        sha256="d" * 64,
        index=DigestSpec(size=100, sha256="e" * 64),
    )
    previous_manifest = make_manifest("0.3.4", "b" * 40, None if failure == "unsupported" else spec)
    older_manifest = make_manifest("0.3.3", "e" * 40, spec)
    good_metadata = {
        "assets": [
            {
                "name": UPDATE_DATA_NAME,
                "state": "uploaded",
                "size": spec.size,
                "digest": f"sha256:{spec.sha256}",
            }
        ]
    }
    bad_digest_metadata = {
        "assets": [
            {
                "name": UPDATE_DATA_NAME,
                "state": "uploaded",
                "size": spec.size,
                "digest": f"sha256:{'f' * 64}",
            }
        ]
    }
    manifests = {"v0.3.4": previous_manifest, "v0.3.3": older_manifest}
    release_metadata: dict[str, dict[str, object] | None] = {
        "v0.3.4": None if failure == "metadata" else bad_digest_metadata if failure == "digest" else good_metadata,
        "v0.3.3": good_metadata,
    }
    older_index = make_baseline_index(
        "0.3.3",
        "e" * 40,
        {"linux-x86_64": {"package-manifest.json": FileEntry(path="package-manifest.json", size=1, sha256="c" * 64)}},
        frozenset(),
    )

    def fake_read(
        tag: str, _candidate: declarations.UpdateDeclaration
    ) -> tuple[dict[str, object], UpdateManifest] | None:
        if tag == "v0.3.4" and failure == "metadata_error":
            raise RuntimeError("release metadata unavailable")
        release_data = release_metadata[tag]
        if release_data is None:
            return None
        return release_data, manifests[tag]

    def fake_fetch(tag: str, manifest: UpdateManifest) -> UpdateDataIndex:
        if tag == "v0.3.4" and failure == "update_error":
            raise UpdateErrorCode.INVALID_URL.error()
        if tag == "v0.3.4" and failure == "index":
            raise IncrementalErrorCode.INDEX_CHECKSUM_MISMATCH.error()
        return older_index.model_copy(update={"version": manifest.version, "commit": manifest.commit})

    monkeypatch.setattr(git_tools, "run_git", fake_run_git)
    monkeypatch.setattr(declarations, "parse_declaration", fake_parse)
    monkeypatch.setattr(history, "read_eligible_release", fake_read)
    monkeypatch.setattr(history, "fetch_update_data_index", fake_fetch)

    baselines = collect_update_data_baselines(current)
    assert ("tag", "--merged", "refs/tags/v0.3.5", "--list", "v*") in git_calls
    assert [baseline.index.version for baseline in baselines] == ["0.3.3"]
    assert baselines[0].previous is False


def test_baseline_scanner_skips_tag_with_mismatched_static_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = declarations.UpdateDeclaration(version="0.3.5", min_upgrade_version="0.2.0", required_updater_protocol=1)

    def fake_run_git(*arguments: str, **_kwargs: object) -> str:
        if arguments[0] == "tag":
            return "v0.3.4\nv0.3.3"
        if arguments[0] == "show":
            return arguments[1].split(":")[0].removeprefix("refs/tags/")
        raise AssertionError(arguments)

    def fake_parse(source: str) -> declarations.UpdateDeclaration:
        version = source.removeprefix("v")
        if version == "0.3.4":
            version = "0.3.3"
        return declarations.UpdateDeclaration(version=version, min_upgrade_version="0.2.0", required_updater_protocol=1)

    seen: list[str] = []

    def fake_read(tag: str, _candidate: declarations.UpdateDeclaration) -> None:
        seen.append(tag)

    monkeypatch.setattr(git_tools, "run_git", fake_run_git)
    monkeypatch.setattr(declarations, "parse_declaration", fake_parse)
    monkeypatch.setattr(history, "read_eligible_release", fake_read)
    assert collect_update_data_baselines(current) == []
    assert seen == ["v0.3.3"]


def test_baseline_scanner_limits_to_recent_ten_eligible_releases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del tmp_path
    current = declarations.UpdateDeclaration(version="0.3.20", min_upgrade_version="0.2.0", required_updater_protocol=1)
    versions = [f"0.3.{number}" for number in range(18, 5, -1)]

    def fake_run_git(*arguments: str, **_kwargs: object) -> str:
        if arguments[0] == "tag":
            return "\n".join(f"v{version}" for version in ["0.3.19", *versions])
        if arguments[0] == "show" and arguments[1] == "refs/tags/v0.3.19:pyproject.toml":
            return "v0.3.18"
        if arguments[0] == "show":
            return arguments[1].split(":")[0].removeprefix("refs/tags/")
        raise AssertionError(arguments)

    def fake_parse(source: str) -> declarations.UpdateDeclaration:
        version = source.removeprefix("v")
        return declarations.UpdateDeclaration(version=version, min_upgrade_version="0.2.0", required_updater_protocol=1)

    spec = UpdateDataSpec(
        name=UPDATE_DATA_NAME,
        format=1,
        size=200,
        sha256="d" * 64,
        index=DigestSpec(size=100, sha256="e" * 64),
    )
    metadata: dict[str, object] = {
        "assets": [
            {
                "name": UPDATE_DATA_NAME,
                "state": "uploaded",
                "size": spec.size,
                "digest": f"sha256:{spec.sha256}",
            }
        ]
    }

    def fake_read(tag: str, _candidate: declarations.UpdateDeclaration) -> tuple[dict[str, object], UpdateManifest]:
        commit = hashlib.sha256(tag.encode()).hexdigest()[:40]
        return metadata, make_manifest(tag.removeprefix("v"), commit, spec)

    def fake_fetch(_tag: str, manifest: UpdateManifest) -> UpdateDataIndex:
        files = {"package-manifest.json": FileEntry(path="package-manifest.json", size=1, sha256="c" * 64)}
        return make_baseline_index(
            manifest.version,
            manifest.commit,
            {"linux-x86_64": files},
            frozenset(),
        )

    monkeypatch.setattr(git_tools, "run_git", fake_run_git)
    monkeypatch.setattr(declarations, "parse_declaration", fake_parse)
    monkeypatch.setattr(history, "read_eligible_release", fake_read)
    monkeypatch.setattr(history, "fetch_update_data_index", fake_fetch)

    baselines = collect_update_data_baselines(current)
    assert [baseline.index.version for baseline in baselines] == versions[:10]
    assert [baseline.previous for baseline in baselines] == [True, *([False] * 9)]

    now = 0.0
    seen: list[str] = []

    def slow_read(tag: str, candidate: declarations.UpdateDeclaration) -> tuple[dict[str, object], UpdateManifest]:
        nonlocal now
        seen.append(tag)
        if len(seen) == 1:
            now += history.HISTORY_BUDGET_SECONDS - 2
            return fake_read(tag, candidate)
        assert history.limit_timeout(30) == 2
        now += 2
        raise subprocess.TimeoutExpired("gh", 2)

    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(history, "read_eligible_release", slow_read)
    retained = collect_update_data_baselines(current)
    assert seen == ["v0.3.18", "v0.3.17"]
    assert [baseline.index.version for baseline in retained] == ["0.3.18"]
    assert history.limit_timeout(30) == 30
