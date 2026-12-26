"""Single-writer local storage for the Christmas album feedback recorder."""

import json
import re
import secrets
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from io import FileIO
from pathlib import Path
from uuid import UUID, uuid4
lazy from tempfile import NamedTemporaryFile
lazy from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from app.config import write_document
from app.version import get_app_version

from .model import Event

_SEGMENT_BYTES = 4 * 1024 * 1024
_TOTAL_BYTES = 32 * 1024 * 1024
_SEGMENT_NAME = re.compile(r"(?:[0-9]{6}|[1-9][0-9]{6,})\.jsonl")


def _check_path(path: Path) -> None:
    # Check ancestors first, including Windows directory junctions and dangling links.
    if ".." in path.parts:
        raise ValueError("Unsafe feedback path")
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode) or part.is_junction():
            raise ValueError("Linked feedback path")
        if not stat.S_ISDIR(info.st_mode) and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
            raise ValueError("Unsafe feedback file")


def _line(event: Event) -> bytes:
    return event.model_dump_json(exclude_none=True).encode() + b"\n"


@dataclass
class _Counts:
    accounts: set[str] = field(default_factory=set)
    cycles: set[UUID] = field(default_factory=set)
    events: int = 0
    size: int = 0

    def add(self, event: Event, size: int) -> None:
        if event.account_id is not None:
            self.accounts.add(event.account_id)
        if event.cycle_id is not None:
            self.cycles.add(event.cycle_id)
        self.events += 1
        self.size += size

    def summary(self) -> dict[str, int]:
        return {"accounts": len(self.accounts), "cycles": len(self.cycles), "events": self.events}


def _scan(path: Path, write: Callable[[bytes], int] | None = None) -> _Counts:
    _check_path(path)
    if path.stat().st_size > _SEGMENT_BYTES:
        raise ValueError("Oversize feedback segment")
    counts = _Counts()
    with path.open("rb") as stream:
        for line in stream:
            # The newline commits a record. Only the final write can be incomplete.
            if not line.endswith(b"\n"):
                break
            event = Event.model_validate_json(line)
            if write is not None:
                write(_line(event))
            counts.add(event, len(line))
    return counts


def _total(segments: dict[Path, _Counts]) -> _Counts:
    total = _Counts()
    for counts in segments.values():
        total.accounts.update(counts.accounts)
        total.cycles.update(counts.cycles)
        total.events += counts.events
        total.size += counts.size
    return total


class FeedbackStore:
    def __init__(self, root: Path) -> None:
        self._root = root.absolute()
        self._identity = self._root / "identity.json"
        self._records = self._root / "records"
        self._writer: FileIO | None = None
        self._segments: dict[Path, _Counts] = {}
        self._counts: _Counts | None = None
        self._created_identity: UUID | None = None

    def _paths(self) -> list[Path]:
        _check_path(self._records)
        if not self._records.exists():
            return []
        paths = (path for path in self._records.iterdir() if _SEGMENT_NAME.fullmatch(path.name))
        return sorted(paths, key=lambda path: int(path.stem))

    def _read_identity(self) -> tuple[UUID, bytes]:
        _check_path(self._identity)
        try:
            data = json.loads(self._identity.read_bytes())
        except RecursionError:
            raise ValueError("Invalid feedback identity") from None
        if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("installation_id", "secret")):
            raise ValueError("Invalid feedback identity")
        installation = UUID(data["installation_id"])
        secret = bytes.fromhex(data["secret"])
        if installation.version != 4 or len(secret) != 32:
            raise ValueError("Invalid feedback identity")
        return installation, secret

    def initialize(self) -> tuple[UUID, bytes]:
        self.close()
        paths = self._paths()
        _check_path(self._identity)
        self._records.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not paths and not self._identity.exists():
            identity = uuid4(), secrets.token_bytes(32)
            write_document(self._identity, {"installation_id": str(identity[0]), "secret": identity[1].hex()})
            self._created_identity = identity[0]
        else:
            identity = self._read_identity()
        self._segments = {path: _scan(path) for path in paths}
        self._counts = _total(self._segments)
        self._prune()
        for path, counts in self._segments.items():
            if path.stat().st_size != counts.size:
                with path.open("r+b") as stream:
                    stream.truncate(counts.size)
        return identity

    def discard_preparation(self) -> None:
        """Remove only the empty identity created for this failed opt-in."""
        created = self._created_identity
        self.close()
        if created is None or self._paths() or self._read_identity()[0] != created:
            return
        self._identity.unlink()
        if not any(self._records.iterdir()):
            self._records.rmdir()
        if not any(self._root.iterdir()):
            self._root.rmdir()

    def _prune(self, incoming: int = 0) -> None:
        assert self._counts is not None
        while self._counts.size + incoming > _TOTAL_BYTES:
            oldest = next(iter(self._segments))
            if len(self._segments) == 1:
                self._close_writer()
            _check_path(oldest)
            oldest.unlink()
            del self._segments[oldest]
            self._counts = _total(self._segments)

    def append(self, event: Event) -> None:
        if self._counts is None:
            raise RuntimeError("Feedback store not initialized")
        line = _line(event)
        if len(line) > min(_SEGMENT_BYTES, _TOTAL_BYTES):
            raise ValueError("Oversize feedback event")
        # A failed eviction must reject the incoming event before it reaches disk.
        self._prune(len(line))
        path = next(reversed(self._segments), None)
        if path is None or self._segments[path].size + len(line) > _SEGMENT_BYTES:
            self._close_writer()
            number = int(path.stem) + 1 if path else 1
            path = self._records / f"{number:06d}.jsonl"
            _check_path(path)
            self._writer = FileIO(path, "xb")
            self._segments[path] = _Counts()
        elif self._writer is None:
            _check_path(path)
            # A failed raw write may have left an incomplete line. Never append to that tail.
            size = self._segments[path].size
            if path.stat().st_size != size:
                with path.open("r+b") as stream:
                    stream.truncate(size)
            self._writer = FileIO(path, "ab")
        try:
            # A single unbuffered write keeps counters at the last confirmed newline.
            if self._writer.write(line) != len(line):
                raise OSError("Incomplete feedback write")
        except OSError:
            self._close_writer()
            raise
        self._segments[path].add(event, len(line))
        self._counts.add(event, len(line))

    def _close_writer(self) -> None:
        if self._writer is not None:
            writer, self._writer = self._writer, None
            writer.close()

    def close(self) -> None:
        self._created_identity = None
        self._counts = None
        self._segments.clear()
        self._close_writer()

    def stats(self) -> dict[str, int]:
        counts = self._counts
        if counts is None:
            counts = _total({path: _scan(path) for path in self._paths()})
        return {**counts.summary(), "size": counts.size}

    def clear(self) -> None:
        self.close()
        for path in self._paths():
            path.unlink()
        self._identity.unlink(missing_ok=True)

    def export(self, path: Path) -> None:
        path = path.absolute()
        _check_path(path)
        _check_path(self._root)
        if path.resolve().is_relative_to(self._root.resolve()):
            raise ValueError("Cannot overwrite feedback storage")
        if path.suffix.lower() != ".zip":
            raise ValueError("Feedback output must be a ZIP file")
        installation, _ = self._read_identity()
        paths = self._paths()
        with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as temporary:
            with ZipFile(temporary, "w") as archive:
                # Fixed ZIP timestamps avoid including the local wall clock.
                records = ZipInfo("events.jsonl")
                records.compress_type = ZIP_DEFLATED
                with archive.open(records, "w") as output:
                    counts = _total({source: _scan(source, output.write) for source in paths})
                manifest = {
                    "schema_version": 1,
                    "export_id": str(uuid4()),
                    "installation_id": str(installation),
                    "event": "2026-12_christmas-album",
                    "app_version": get_app_version(),
                    **counts.summary(),
                }
                archive.writestr(ZipInfo("manifest.json"), json.dumps(manifest), compress_type=ZIP_DEFLATED)
            temporary.close()
            Path(temporary.name).replace(path)
