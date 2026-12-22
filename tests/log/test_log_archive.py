from datetime import date
from pathlib import Path
from threading import Event
from zipfile import ZipFile

import pytest

from app.log import archive as log_archive


def test_calendar_cutoff_and_backlog(tmp_path: Path) -> None:
    keep = ["2024-03-01.log", "2024-02-30.log", "other.log"]
    february = ["2024-02-01.log", "2024-02-29.log"]
    december = "2023-12-31.log"
    for name in [*keep, *february, december]:
        (tmp_path / name).write_bytes(name.encode())
    for day in (1, 2, 3):
        log_archive.archive_logs(tmp_path, date(2024, 1, day))
        assert (tmp_path / december).exists()
    log_archive.archive_logs(tmp_path, date(2024, 1, 4))
    assert not (tmp_path / december).exists()
    with ZipFile(tmp_path / "archive/2023-12.zip") as archive:
        assert archive.read(december) == december.encode()
    (tmp_path / "2024-01-03.log").touch()
    log_archive.archive_logs(tmp_path, date(2024, 3, 4))
    assert sorted(p.name for p in tmp_path.glob("*.log")) == sorted(keep)
    with ZipFile(tmp_path / "archive/2024-02.zip") as archive:
        assert archive.namelist() == february
    with ZipFile(tmp_path / "archive/2024-01.zip") as archive:
        assert archive.read("2024-01-03.log") == b""


def test_partial_cleanup_and_late_files(tmp_path: Path) -> None:
    today = date(2024, 3, 4)
    first = tmp_path / "2024-02-01.log"
    first.write_bytes(b"first")
    log_archive.archive_logs(tmp_path, today)
    first.write_bytes(b"first")
    log_archive.archive_logs(tmp_path, today)
    assert not first.exists()
    late = tmp_path / "2024-02-02.log"
    late.write_bytes(b"late")
    log_archive.archive_logs(tmp_path, today)
    assert not late.exists()
    with ZipFile(tmp_path / "archive/2024-02.zip") as archive:
        assert archive.namelist() == [first.name, late.name]
        assert archive.read(first.name) == b"first"
        assert archive.read(late.name) == b"late"


@pytest.mark.parametrize("failure", ["conflict", "corrupt", "write", "publish"])
def test_failed_month_preserves_both_copies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    source = tmp_path / "2024-02-01.log"
    source.write_bytes(b"local")
    target = tmp_path / "archive/2024-02.zip"
    target.parent.mkdir()
    with ZipFile(target, "w") as archive:
        archive.writestr(source.name if failure == "conflict" else "2024-02-02.log", b"old")

    def fail(*_args: object) -> None:
        raise OSError("disk error")

    if failure == "corrupt":
        target.write_bytes(b"broken")
    elif failure == "write":
        monkeypatch.setattr(ZipFile, "write", fail)
    elif failure == "publish":
        monkeypatch.setattr(Path, "replace", fail)
    original = target.read_bytes()
    log_archive.archive_logs(tmp_path, date(2024, 3, 4))
    assert source.read_bytes() == b"local"
    assert target.read_bytes() == original
    assert list(target.parent.iterdir()) == [target]


def test_rotation_during_startup_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scan = log_archive.archive_logs
    started = Event()
    resume = Event()
    finished = Event()

    def delayed_scan(directory: Path, today: date) -> None:
        scan(directory, today)
        if started.is_set():
            finished.set()
        else:
            started.set()
            resume.wait(5)

    monkeypatch.setattr(log_archive, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(log_archive, "archive_logs", delayed_scan)
    first = tmp_path / "2000-01-01.log"
    first.touch()
    with log_archive.log_archiving():
        assert started.wait(5)
        assert not first.exists()
        late = tmp_path / "2000-01-02.log"
        late.touch()
        log_archive.on_log_rotation([])
        log_archive.on_log_rotation([])
        resume.set()
        assert finished.wait(5)
        assert not late.exists()
    with ZipFile(tmp_path / "archive/2000-01.zip") as archive:
        assert archive.namelist() == [first.name, late.name]
