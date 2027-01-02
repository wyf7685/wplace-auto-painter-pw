from collections import Counter
from pathlib import Path
lazy from concurrent.futures import Future, ThreadPoolExecutor

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal

lazy from app.wplace.progress import PaintPhase, PaintSnapshot

from ..runtime import RuntimeState
from ..signals import slot
from .model import AccountStatus
lazy from ..config.session import SavedAccount
lazy from .page import PaintStatusPage
lazy from .persistence import History, load_snapshots, save_snapshots


def _remap[T](values: dict[str, T], sources: dict[str, str]) -> dict[str, T]:
    return {name: values[old] for name, old in sources.items() if old in values}


class ProgressCoordinator(QObject):
    """Bind saved accounts to observations independently of when the status page is opened."""

    _loaded = Signal()

    def __init__(self, path: Path) -> None:
        super().__init__()
        self._path = path
        self._page: PaintStatusPage | None = None
        self._accounts: tuple[SavedAccount, ...] = ()
        self._unique: dict[str, SavedAccount] = {}
        self._generation: int | None = None
        self._snapshots: dict[str, PaintSnapshot] = {}
        self._history: History = {}
        self._disk_names: dict[str, str] | None = None
        self._writable = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="paint-snapshots")
        self._write: Future[None] | None = None
        self._loaded.connect(self._restore)
        self._read: Future[History | None] | None = self._executor.submit(load_snapshots, path)
        self._read.add_done_callback(lambda _: self._loaded.emit())

    @slot
    def _restore(self) -> None:
        if self._read is None:
            return
        disk = self._read.result()
        self._read = None
        sources, self._disk_names = self._disk_names, None
        if disk is None:
            return
        self._writable = True
        # A slow read may span a rename, a deletion, or a new observation (even after a clock rollback).
        restored = disk if sources is None else _remap(disk, sources)
        self._history = restored | self._history
        if self._history != disk:
            self._persist()
        self._refresh()

    def _persist(self) -> None:
        if not self._writable:
            return
        # Only queued writes can be cancelled. A running atomic replacement finishes before its successor.
        if self._write is not None:
            self._write.cancel()
        self._write = self._executor.submit(save_snapshots, self._path, self._history.copy())

    @slot
    def set_accounts(self, accounts: tuple[SavedAccount, ...], reloaded: bool) -> None:
        if not reloaded and accounts == self._accounts:
            return
        counts = Counter(account.identifier for account in accounts)
        unique = {a.identifier: a for a in accounts if a.identifier and counts[a.identifier] == 1}
        if reloaded:
            # A reload recreates draft keys by position. Only an unambiguous name can cross that boundary.
            sources = {name: name for name in unique}
        else:
            previous = {a.key: name for name, a in self._unique.items()}
            sources = {name: previous[a.key] for name, a in unique.items() if a.key in previous}
        self._accounts = accounts
        self._unique = unique
        self._snapshots = {
            name: snapshot if snapshot.identifier == name else snapshot.model_copy(update={"identifier": name})
            for name, snapshot in _remap(self._snapshots, sources).items()
        }
        # A malformed or ambiguous account list cannot establish that a cached identity is an orphan.
        if len(unique) == len(accounts):
            if self._read is not None:
                self._disk_names = sources if self._disk_names is None else _remap(self._disk_names, sources)
            mapped = _remap(self._history, sources)
            if mapped != self._history:
                self._history = mapped
                self._persist()
        self._refresh(reloaded=reloaded)

    @slot
    def attach(self, page: PaintStatusPage) -> None:
        self._page = page
        self._refresh()

    def _status(self, account: SavedAccount) -> AccountStatus:
        name = account.identifier
        snapshot = self._snapshots.get(name)
        resources = self._history.get(name) if name in self._unique else None
        live = snapshot if self._generation is not None else None
        return AccountStatus(
            key=account.key,
            identifier=name,
            minimum=live.minimum if live is not None else account.minimum,
            snapshot=snapshot,
            resources=resources,
            historical=resources is not None and (live is None or live.resources is None),
        )

    def _refresh(self, *, reloaded: bool = False) -> None:
        if self._page is not None:
            self._page.set_accounts([self._status(account) for account in self._accounts], reloaded=reloaded)

    def set_runtime_state(self, state: RuntimeState, generation: int) -> None:
        if state is RuntimeState.RUNNING:
            self._generation = generation
            self._snapshots.clear()
        elif state is RuntimeState.STOPPING or self._generation is None:
            return
        else:
            self._generation = None
            # Cancellation can prevent a staggered account from entering its session at all.
            for name, snapshot in self._snapshots.items():
                if snapshot.phase not in (PaintPhase.FAILED, PaintPhase.FINISHED, PaintPhase.STOPPED):
                    self._snapshots[name] = snapshot.model_copy(
                        update={"phase": PaintPhase.STOPPED, "operation": None, "reason": None, "deadline": None}
                    )
        self._refresh()

    @slot
    def record(self, generation: int, snapshot: PaintSnapshot) -> None:
        # Check on the GUI thread, after queued delivery, not at emission time in the worker.
        name = snapshot.identifier
        if generation != self._generation or (account := self._unique.get(name)) is None:
            return
        self._snapshots[name] = snapshot
        if snapshot.resources is not None and snapshot.resources != self._history.get(name):
            self._history[name] = snapshot.resources
            self._persist()
        if self._page is not None:
            self._page.update_account(self._status(account))

    def shutdown(self) -> None:
        self._page = None
        # The worker has joined, but app.exec() may have returned before its final resource signals arrived.
        QCoreApplication.sendPostedEvents(self, QEvent.Type.MetaCall)
        self._restore()
        self._generation = None
        self._executor.shutdown(wait=True)
