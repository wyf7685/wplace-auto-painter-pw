import threading
from contextlib import contextmanager
lazy import shutil
lazy from collections.abc import Generator
lazy from datetime import UTC, date, datetime, timedelta
lazy from pathlib import Path
lazy from tempfile import NamedTemporaryFile
lazy from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

lazy from app.const import LOGS_DIR
lazy from app.log import logger

ARCHIVE_DELAY_DAYS = 3


def _reject_linked_archive(path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise OSError(f"Refusing linked log archive path: {path}")


def _verify(path: Path, expected: set[str], sources: list[Path]) -> None:
    with ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(expected) or set(names) != expected:
            raise BadZipFile(f"Unexpected members in {path}")
        # Reading to EOF checks CRC as well as equality with any remaining originals.
        for source in sources:
            with archive.open(source.name) as member, source.open("rb") as original:
                while chunk := member.read(1024 * 1024):
                    if original.read(len(chunk)) != chunk:
                        raise ValueError(f"Archive content differs from {source}")
                if original.read(1):
                    raise ValueError(f"Archive content differs from {source}")
        for name in expected.difference(source.name for source in sources):
            with archive.open(name) as member:
                while member.read(1024 * 1024):
                    pass


def _archive_month(target: Path, sources: list[Path]) -> None:
    _reject_linked_archive(target.parent.parent)
    target.parent.mkdir(exist_ok=True)
    _reject_linked_archive(target.parent)
    _reject_linked_archive(target)

    existing: set[str] = set()
    if target.exists():
        with ZipFile(target) as archive:
            existing = set(archive.namelist())
    additions = [source for source in sources if source.name not in existing]
    if additions:
        with NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as handle:
            temp = Path(handle.name)
        try:
            # Append only to a private copy, never to the published archive.
            if existing:
                shutil.copyfile(target, temp)
            with ZipFile(temp, "a" if existing else "w", compression=ZIP_DEFLATED) as archive:
                for source in additions:
                    archive.write(source, source.name)
            _verify(temp, existing.union(source.name for source in additions), sources)
            _reject_linked_archive(target)
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    else:
        _verify(target, existing, sources)

    for source in sources:
        try:
            source.unlink()
        except OSError:
            logger.exception("Failed to remove archived log {}", source)


def archive_logs(logs_dir: Path, today: date) -> None:
    cutoff = (today - timedelta(days=ARCHIVE_DELAY_DAYS)).replace(day=1)
    groups: dict[str, list[Path]] = {}
    for path in logs_dir.glob("????-??-??.log", case_sensitive=True):
        try:
            day = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if day < cutoff and path.stem == day.isoformat() and path.is_file(follow_symlinks=False):
            groups.setdefault(path.name[:7], []).append(path)
    for month, sources in sorted(groups.items()):
        try:
            _archive_month(logs_dir / "archive" / f"{month}.zip", sorted(sources))
        except Exception:
            logger.exception("Failed to archive logs for {}", month)


class _ArchiveWorker:
    def __init__(self) -> None:
        self.requested = threading.Event()
        self.stopping = threading.Event()

    def run(self) -> None:
        while True:
            self.requested.clear()
            try:
                archive_logs(LOGS_DIR, datetime.now(UTC).astimezone().date())
            except Exception:
                logger.exception("Failed to scan daily logs")
            if self.stopping.is_set():
                return
            self.requested.wait()
            if self.stopping.is_set():
                return


_worker: _ArchiveWorker | None = None


def on_log_rotation(_files: list[str]) -> None:
    # The Loguru sink must never block on compression or re-enter the logger.
    if (worker := _worker) is not None:
        worker.requested.set()


@contextmanager
def log_archiving() -> Generator[None]:
    global _worker
    worker = _ArchiveWorker()
    thread = threading.Thread(target=worker.run, name="log-archive")
    thread.start()
    _worker = worker
    try:
        yield
    finally:
        _worker = None
        worker.stopping.set()
        worker.requested.set()
        thread.join()
