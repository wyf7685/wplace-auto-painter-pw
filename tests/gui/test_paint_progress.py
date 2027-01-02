import json
import os
import threading
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

import app.gui.progress.coordinator as coordinator
import app.gui.runtime as runtime_module
from app import const
from app.gui.config.editor import ConfigEditorWidget
from app.gui.config.session import SavedAccount
from app.gui.progress.coordinator import ProgressCoordinator
from app.gui.progress.persistence import History, load_snapshots, save_snapshots
from app.gui.runtime import RuntimeState, TaskRuntime
from app.log import logger
from app.schemas.wplace import Charges
from app.wplace.progress import (
    AccountObservation,
    PaintPhase,
    PaintResources,
    PaintSessionStats,
    PaintSnapshot,
    ProgressCallback,
    WaitReason,
)
from tests.config.gui.helpers import reload_users, wait_for_editor, wait_until

ALPHA = SavedAccount("user-1", "alpha", 30)
BETA = SavedAccount("user-2", "beta", 40)


@pytest.fixture(autouse=True)
def app() -> Iterator[QApplication]:
    instance = QApplication.instance() or QApplication([])
    assert isinstance(instance, QApplication)
    yield instance
    instance.processEvents()


def _resources(user_id: int, *, pending: bool = False, hour: int = 12) -> PaintResources:
    return PaintResources(
        observation=AccountObservation(
            id=user_id,
            name=f"Player {user_id}",
            level=7.2,
            pixels_painted=900,
            droplets=241,
            charges=Charges.model_validate({"count": 200.5, "max": 220, "cooldownMs": 30_000}),
            observed_at=datetime(2026, 12, 24, hour, tzinfo=UTC),
        ),
        pending=pending,
    )


def _snapshot(resources: PaintResources | None, *, minimum: int = 30) -> PaintSnapshot:
    return PaintSnapshot(
        identifier="alpha",
        minimum=minimum,
        phase=PaintPhase.WAITING,
        reason=WaitReason.RETRY,
        deadline=12345,
        resources=resources,
        stats=PaintSessionStats(batches=1, pixels=150, last_pixels=150, retries=1),
    )


@contextmanager
def _opened(path: Path) -> Generator[ProgressCoordinator]:
    progress = ProgressCoordinator(path)
    try:
        wait_until(lambda: progress._read is None)
        yield progress
    finally:
        progress.shutdown()


def test_restart_preserves_pending_observation_but_no_schedule_or_statistics(tmp_path: Path) -> None:
    path = tmp_path / "paint-snapshots.json"
    pending = _resources(1, pending=True)
    with _opened(path) as progress:
        progress.set_accounts((ALPHA,), True)
        progress.set_runtime_state(RuntimeState.RUNNING, 1)
        progress.record(1, _snapshot(pending))
    users = json.loads(path.read_bytes())["users"]
    assert users == {"alpha": pending.model_dump(mode="json", by_alias=True)}
    assert set(users["alpha"]["observation"]) == {
        "id",
        "name",
        "level",
        "pixels_painted",
        "droplets",
        "charges",
        "observed_at",
    }
    with _opened(path) as restarted:
        restarted.set_accounts((ALPHA,), True)
        offline = restarted._status(ALPHA)
        assert offline.resources == pending
        assert offline.historical
        assert offline.snapshot is None
        restarted.set_runtime_state(RuntimeState.RUNNING, 2)
        restarted.record(2, PaintSnapshot(identifier="alpha", phase=PaintPhase.QUEUED, minimum=30))
        queued = restarted._status(ALPHA)
        assert queued.resources == pending
        assert queued.historical
        assert queued.snapshot is not None
        assert queued.snapshot.phase is PaintPhase.QUEUED
        restarted.record(2, _snapshot(None))
        assert restarted._status(ALPHA).resources == pending
        fresh = _resources(2)
        restarted.record(2, _snapshot(fresh))
        assert not restarted._status(ALPHA).historical
    assert load_snapshots(path) == {"alpha": fresh}


def test_saved_threshold_is_separate_from_active_run_and_late_progress(tmp_path: Path) -> None:
    path = tmp_path / "paint-snapshots.json"
    active = _resources(3)
    saved = SavedAccount(ALPHA.key, "alpha", 70)
    with _opened(path) as progress:
        progress.set_accounts((ALPHA, BETA), True)
        progress.set_runtime_state(RuntimeState.RUNNING, 9)
        progress.record(9, _snapshot(active, minimum=15))
        progress.record(9, PaintSnapshot(identifier="beta", minimum=40, phase=PaintPhase.FAILED))
        progress.set_accounts((saved, BETA), False)
        assert progress._status(saved).minimum == 15
        progress.set_runtime_state(RuntimeState.STOPPING, 9)
        progress.set_runtime_state(RuntimeState.ERROR, 9)
        progress.record(9, _snapshot(_resources(4)))
        stopped = progress._status(saved)
        assert stopped.minimum == 70
        assert stopped.resources == active
        assert stopped.snapshot is not None
        assert stopped.snapshot.phase is PaintPhase.STOPPED
        assert stopped.snapshot.deadline is None
        assert stopped.snapshot.reason is None
        assert stopped.snapshot.stats.pixels == 150
        failed = progress._status(BETA).snapshot
        assert failed is not None
        assert failed.phase is PaintPhase.FAILED
        progress.set_runtime_state(RuntimeState.RUNNING, 10)
        progress.record(9, _snapshot(_resources(5)))
        next_run = progress._status(saved)
        assert next_run.snapshot is None
        assert next_run.historical
        assert next_run.resources == active
    assert load_snapshots(path) == {"alpha": active}


def test_reload_by_name_commit_by_key_and_never_guess_duplicate_identity(tmp_path: Path) -> None:
    path = tmp_path / "paint-snapshots.json"
    alice, bob = _resources(11), _resources(22)
    save_snapshots(path, {"alpha": alice, "beta": bob, "deleted": _resources(33)})
    swapped = (SavedAccount(ALPHA.key, "beta", 25), SavedAccount(BETA.key, "alpha", 35))
    with _opened(path) as progress:
        progress.set_accounts((ALPHA, BETA), True)
        progress.set_accounts(swapped, True)
        assert [progress._status(a).resources for a in swapped] == [bob, alice]
        progress.set_accounts((ALPHA, BETA), False)
        assert [progress._status(a).resources for a in (ALPHA, BETA)] == [bob, alice]
    assert load_snapshots(path) == {"alpha": bob, "beta": alice}
    with _opened(path) as progress:
        duplicate = SavedAccount("user-3", "alpha", 30)
        progress.set_accounts((ALPHA, BETA, duplicate), True)
        assert all(progress._status(a).resources is None for a in (ALPHA, duplicate))
        assert progress._status(BETA).resources == alice
        progress.set_accounts((ALPHA, BETA), False)
        assert progress._status(ALPHA).resources is None
        recreated = SavedAccount("user-4", "beta", 30)
        progress.set_accounts((ALPHA, recreated), False)
        assert progress._status(recreated).resources is None
    assert load_snapshots(path) == {}


@pytest.mark.usefixtures("_isolated_config")
def test_failed_users_load_cannot_prune_and_repaired_reload_binds_accounts(tmp_path: Path) -> None:
    path = tmp_path / "paint-snapshots.json"
    original = {"alpha": _resources(1), "old": _resources(2)}
    save_snapshots(path, original)
    const.USERS_CONFIG_FILE.write_text("{", encoding="utf8")
    with _opened(path) as progress:
        editor = ConfigEditorWidget()
        editor.accounts_changed.connect(progress.set_accounts)
        try:
            wait_for_editor(editor)
            assert not editor.user_detail_card.isEnabled()
            assert progress._history == original
            const.USERS_CONFIG_FILE.write_text(
                json.dumps({"users": [{"identifier": "alpha", "min_paint_charges": "bad"}]}), encoding="utf8"
            )
            reload_users(editor)
            (saved,) = progress._accounts
            assert saved.minimum is None
            assert progress._status(saved).resources == original["alpha"]
        finally:
            editor.shutdown()
            editor.close()
            editor.deleteLater()
    assert load_snapshots(path) == {"alpha": original["alpha"]}


def test_corrupt_records_are_isolated_and_cannot_restore_invalid_clocks(tmp_path: Path) -> None:
    path = tmp_path / "paint-snapshots.json"
    valid = _resources(7)
    good = valid.model_dump(mode="json", by_alias=True)
    broken = {
        "bad-clock": {"observation": good["observation"] | {"observed_at": "2026-12-24T01:10:00"}},
        "bad-number": {"observation": good["observation"] | {"droplets": -1}},
        "bad-status": good | {"pending": "false"},
        "bad-record": 10,
    }
    path.write_text(json.dumps({"users": {"alpha": good, **broken}}), encoding="utf8")
    assert load_snapshots(path) == {"alpha": valid}
    path.write_text("not-json", encoding="utf8")
    assert load_snapshots(path) == {}


def test_read_error_disables_disk_writes_but_not_live_progress(tmp_path: Path) -> None:
    path = tmp_path / "paint-snapshots.json"
    path.mkdir()
    with _opened(path) as progress:
        path.rmdir()
        progress.set_accounts((ALPHA,), True)
        progress.set_runtime_state(RuntimeState.RUNNING, 1)
        progress.record(1, _snapshot(_resources(9)))
        assert progress._status(ALPHA).resources == _resources(9)
    assert not path.exists()


def test_late_read_replays_swaps_without_reverting_new_identity_or_reviving_deletions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "paint-snapshots.json"
    old, current, untouched = _resources(1), _resources(2, hour=10), _resources(3)
    save_snapshots(path, {"alpha": old, "beta": untouched, "third": old})
    release = threading.Event()

    def slow_read(source: Path) -> History | None:
        result = load_snapshots(source)
        assert release.wait(5)
        return result

    monkeypatch.setattr(coordinator, "load_snapshots", slow_read)
    progress = ProgressCoordinator(path)
    swapped = (SavedAccount(ALPHA.key, "beta", 30), SavedAccount(BETA.key, "alpha", 40))
    try:
        progress.set_accounts((ALPHA, BETA, SavedAccount("user-3", "third", 50)), True)
        progress.set_runtime_state(RuntimeState.RUNNING, 1)
        progress.record(1, _snapshot(current))
        progress.set_runtime_state(RuntimeState.STOPPED, 1)
        progress.set_accounts((*swapped, SavedAccount("user-4", "third", 20)), False)
        assert progress._status(swapped[0]).resources == current
        release.set()
        wait_until(lambda: progress._read is None)
        assert [progress._status(a).resources for a in progress._accounts] == [current, untouched, None]
    finally:
        release.set()
        progress.shutdown()
    assert load_snapshots(path) == {"alpha": untouched, "beta": current}


def test_only_latest_pending_write_runs_and_phase_changes_do_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "paint-snapshots.json"
    entered, release = threading.Event(), threading.Event()
    writes: list[History] = []

    def slow_write(target: Path, history: History) -> None:
        assert threading.current_thread() is not threading.main_thread()
        entered.set()
        assert release.wait(5)
        writes.append(history)
        save_snapshots(target, history)

    monkeypatch.setattr(coordinator, "save_snapshots", slow_write)
    first = _resources(11)
    last = _resources(11, pending=True, hour=13)
    with _opened(path) as progress:
        progress.set_accounts((ALPHA,), True)
        progress.set_runtime_state(RuntimeState.RUNNING, 1)
        try:
            progress.record(1, _snapshot(first))
            assert entered.wait(5)
            progress.record(1, _snapshot(_resources(11, hour=13)))
            progress.record(1, _snapshot(last))
        finally:
            release.set()
        wait_until(lambda: progress._write is not None and progress._write.done())
        progress.record(1, PaintSnapshot(identifier="alpha", minimum=30, phase=PaintPhase.FAILED, resources=last))
        progress.set_runtime_state(RuntimeState.ERROR, 1)
    assert writes == [{"alpha": first}, {"alpha": last}]
    assert load_snapshots(path) == {"alpha": last}


def test_snapshot_write_failure_preserves_old_file_and_allows_fresh_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "paint-snapshots.json"
    old = _resources(1)
    save_snapshots(path, {"alpha": old})
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), diagnose=False)
    replace = Path.replace

    def deny(source: Path, target: Path) -> Path:
        if target == path:
            raise PermissionError("read-only")
        return replace(source, target)

    try:
        with _opened(path) as progress:
            progress.set_accounts((ALPHA,), True)
            progress.set_runtime_state(RuntimeState.RUNNING, 1)
            with monkeypatch.context() as patch:
                patch.setattr(Path, "replace", deny)
                progress.record(1, _snapshot(_resources(1, pending=True)))
                wait_until(lambda: progress._write is not None and progress._write.done())
                assert load_snapshots(path) == {"alpha": old}
                assert any("Cannot save paint snapshots" in m and "PermissionError" in m for m in messages)
            progress.record(1, _snapshot(_resources(2)))
    finally:
        logger.remove(sink)
    assert load_snapshots(path) == {"alpha": _resources(2)}
    assert list(tmp_path.iterdir()) == [path]


def test_exit_drains_worker_observation_without_a_running_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "paint-snapshots.json"
    pending = _resources(17, pending=True)

    async def finish(_failed: object, *, on_progress: ProgressCallback) -> bool:
        on_progress(_snapshot(pending))
        return True

    monkeypatch.setattr(runtime_module, "run_painter", finish)
    progress = ProgressCoordinator(path)
    runtime = TaskRuntime()
    runtime.progress_changed.connect(progress.record)
    runtime.state_changed.connect(lambda state: progress.set_runtime_state(state, runtime.generation))
    progress.set_accounts((ALPHA,), True)
    try:
        assert runtime.start()
        runtime.join(timeout=5)
    finally:
        progress.shutdown()
    assert load_snapshots(path) == {"alpha": pending}
