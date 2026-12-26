import json
from io import FileIO
from pathlib import Path
from uuid import UUID, uuid4
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from app.version import get_app_version
from app.wplace.album.feedback import Feedback, FeedbackStats, storage
from app.wplace.album.feedback.model import Event
from app.wplace.album.feedback.storage import FeedbackStore


def _event(seq: int = 0) -> Event:
    return Event(event="run_started", run_id=uuid4(), seq=seq, elapsed_ms=0, account_id="a" * 32, cycle_id=uuid4())


def test_identity_requires_opt_in_and_clear_rotates_it(tmp_path: Path) -> None:
    root = tmp_path / "feedback"
    store = FeedbackStore(root)
    assert store.stats() == {"accounts": 0, "cycles": 0, "events": 0, "size": 0}
    store.clear()
    with pytest.raises(FileNotFoundError):
        store.export(tmp_path / "empty.zip")
    assert not root.exists()

    installation, secret = store.initialize()
    assert installation.version == 4
    assert len(secret) == 32
    store.append(_event())
    store.close()
    reopened = FeedbackStore(root)
    assert reopened.initialize() == (installation, secret)
    reopened.clear()
    assert not (root / "identity.json").exists()
    assert reopened.stats()["events"] == 0
    new_id, new_secret = reopened.initialize()
    assert new_id != installation
    assert new_secret != secret


def test_export_is_whitelisted_and_revalidates_each_snapshot(tmp_path: Path) -> None:
    root = tmp_path / "feedback"
    store = FeedbackStore(root)
    installation, secret = store.initialize()
    event = _event()
    store.append(event)
    archive = tmp_path / "feedback.zip"
    (root / "records" / "notes.jsonl").write_bytes(b"private notes")
    store.export(archive)
    store.close()
    with ZipFile(archive) as package:
        assert sorted(package.namelist()) == ["events.jsonl", "manifest.json"]
        manifest = json.loads(package.read("manifest.json"))
        assert UUID(manifest["export_id"]).version == 4
        assert manifest == {
            "schema_version": 1,
            "export_id": manifest["export_id"],
            "installation_id": str(installation),
            "event": "2026-12_christmas-album",
            "app_version": get_app_version(),
            "accounts": 1,
            "cycles": 1,
            "events": 1,
        }
        assert package.read("events.jsonl") == (event.model_dump_json(exclude_none=True) + "\n").encode()
        assert all(secret.hex().encode() not in package.read(name) for name in package.namelist())

    segment = root / "records" / "000001.jsonl"
    # Alternate JSON encoding should never be copied verbatim from storage.
    raw = event.model_dump_json(exclude_none=True).replace("run_started", r"run_\u0073tarted")
    segment.write_bytes((raw + "\n").encode())
    store.export(archive)
    with ZipFile(archive) as package:
        assert json.loads(package.read("manifest.json"))["export_id"] != manifest["export_id"]
        assert package.read("events.jsonl") == (event.model_dump_json(exclude_none=True) + "\n").encode()

    previous = archive.read_bytes()
    with segment.open("ab") as stream:
        stream.write(b'{"token":"private credential"}\n')
    with pytest.raises(ValidationError):
        store.export(archive)
    assert archive.read_bytes() == previous
    assert set(tmp_path.iterdir()) == {root, archive}


def test_rotation_prunes_oldest_without_losing_shared_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _event()
    second = _event(1).model_copy(update={"account_id": "b" * 32})
    third = second.model_copy(update={"seq": 2})
    fourth = _event(3).model_copy(update={"account_id": "b" * 32})
    size = len(first.model_dump_json(exclude_none=True).encode()) + 1
    monkeypatch.setattr(storage, "_SEGMENT_BYTES", size * 2)
    monkeypatch.setattr(storage, "_TOTAL_BYTES", size * 3)
    root = tmp_path / "feedback"
    store = FeedbackStore(root)
    store.initialize()
    store.append(first)
    store.append(second)
    store.append(third)
    assert store.stats() == {"accounts": 2, "cycles": 2, "events": 3, "size": size * 3}
    store.append(fourth)
    store.close()
    assert [p.name for p in (root / "records").iterdir()] == ["000002.jsonl"]
    assert store.stats() == {"accounts": 1, "cycles": 2, "events": 2, "size": size * 2}
    archive = tmp_path / "snapshot.zip"
    store.export(archive)
    with ZipFile(archive) as package:
        lines = package.read("events.jsonl").splitlines()
        assert [Event.model_validate_json(line) for line in lines] == [third, fourth]


@pytest.mark.parametrize("segments", [1, 2])
def test_locked_oldest_rejects_new_events_until_space_is_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, segments: int
) -> None:
    root = tmp_path / "feedback"
    records = root / "records"
    archive = tmp_path / "snapshot.zip"
    events = [_event(i) for i in range(segments + 3)]
    size = len(events[0].model_dump_json(exclude_none=True).encode()) + 1
    monkeypatch.setattr(storage, "_SEGMENT_BYTES", size)
    monkeypatch.setattr(storage, "_TOTAL_BYTES", size * segments)
    reports: list[FeedbackStats] = []
    sink = Feedback(root, reports.append)
    unlink = Path.unlink

    def locked(path: Path, *, missing_ok: bool = False) -> None:
        if path == records / "000001.jsonl":
            raise PermissionError("segment in use")
        unlink(path, missing_ok=missing_ok)

    def exported() -> list[Event]:
        sink.export(archive)
        with ZipFile(archive) as package:
            return [Event.model_validate_json(line) for line in package.read("events.jsonl").splitlines()]

    try:
        sink.set_enabled(True)
        for event in events[:segments]:
            sink.record(event, sink.generation)
        full = sink.stats()
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", locked)
            for event in events[segments:-1]:
                sink.record(event, sink.generation)
            assert sink.stats() == full.model_copy(update={"failed": True, "dropped": 2})
            assert sorted(path.stat().st_size for path in records.iterdir()) == [size] * segments
            assert exported() == events[:segments]
        sink.record(events[-1], sink.generation)
        recovered = sink.stats()
        assert recovered == full.model_copy(update={"dropped": 2})
        assert reports[-1] == recovered
        assert exported() == [*events[1:segments], events[-1]]
    finally:
        sink.close()


@pytest.mark.parametrize("short_write", [True, False])
def test_resume_after_partial_write_in_same_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, short_write: bool
) -> None:
    class InterruptedFile(FileIO):
        def write(self, data: object, /) -> int:
            assert isinstance(data, bytes)
            if self.tell() == 0:
                return len(data) if super().write(data) == len(data) else 0
            super().write(data[:10])
            if short_write:
                return 10
            raise OSError("disk full")

    store = FeedbackStore(tmp_path / "feedback")
    store.initialize()
    first, last = _event(1), _event(3)
    with monkeypatch.context() as patch:
        patch.setattr(storage, "FileIO", InterruptedFile)
        store.append(first)
        before = store.stats()
        with pytest.raises(OSError, match="Incomplete feedback write" if short_write else "disk full"):
            store.append(_event(2))
    assert store.stats() == before
    archive = tmp_path / "feedback.zip"
    store.export(archive)
    with ZipFile(archive) as package:
        assert Event.model_validate_json(package.read("events.jsonl")) == first
    store.append(last)
    store.close()
    assert store.stats()["events"] == 2
    store.export(archive)
    with ZipFile(archive) as package:
        assert [Event.model_validate_json(line) for line in package.read("events.jsonl").splitlines()] == [first, last]


def test_partial_write_recovery_and_clear_after_corruption(tmp_path: Path) -> None:
    store = FeedbackStore(tmp_path)
    store.initialize()
    first, second = _event(), _event(1)
    store.append(first)
    store.close()
    records = tmp_path / "records"
    segment = records / "000001.jsonl"
    with segment.open("ab") as stream:
        stream.write(b'{"run_id":"')
    assert store.stats()["events"] == 1
    store.initialize()
    store.append(second)
    store.close()
    assert [Event.model_validate_json(line) for line in segment.read_bytes().splitlines()] == [first, second]

    notes = records / "archive.jsonl"
    notes.write_bytes(b"unrelated")
    segment.write_bytes(b"broken\n")
    identity = tmp_path / "identity.json"
    identity.write_bytes(b"broken")
    with pytest.raises(json.JSONDecodeError):
        store.initialize()
    store.clear()
    assert not identity.exists()
    assert not segment.exists()
    assert notes.read_bytes() == b"unrelated"


def test_export_refuses_storage_paths(tmp_path: Path) -> None:
    store = FeedbackStore(tmp_path)
    identity = store.initialize()
    store.append(_event())
    store.close()
    for path in (tmp_path / "identity.json", tmp_path / "records" / "000001.jsonl", tmp_path / "archive.zip"):
        with pytest.raises(ValueError, match="overwrite"):
            store.export(path)
    assert store.initialize() == identity
    assert store.stats()["events"] == 1


def test_linked_record_directory_cannot_redirect_clear_or_export(tmp_path: Path) -> None:
    root = tmp_path / "feedback"
    store = FeedbackStore(root)
    store.initialize()
    records = root / "records"
    records.rmdir()
    external = tmp_path / "external"
    external.mkdir()
    private = external / "000001.jsonl"
    private.write_bytes(b"private")
    try:
        records.symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    with pytest.raises(ValueError, match="Linked"):
        store.export(tmp_path / "feedback.zip")
    with pytest.raises(ValueError, match="Linked"):
        store.clear()
    with pytest.raises(ValueError, match="Linked"):
        store.initialize()
    assert private.read_bytes() == b"private"
