lazy from collections.abc import Callable

lazy from app.version import UNKNOWN_VERSION

lazy from ..state import CachedReleaseNotes, GUIState
lazy from .model import ACTIONABLE_UPDATE_STATES, UpdateSnapshot


class ReleaseNotesCache:
    def __init__(self, state: GUIState, *, on_persist: Callable[[], None] | None = None) -> None:
        self._state = state
        self._on_persist = on_persist

    def _persist(self) -> None:
        if self._on_persist is not None:
            self._on_persist()

    @property
    def dismissed_version(self) -> str | None:
        return self._state.dismissed_update_version

    def set_dismissed(self, version: str, checked: bool) -> None:
        previous = self._state.dismissed_update_version
        if checked:
            self._state.dismissed_update_version = version
        elif previous == version:
            self._state.dismissed_update_version = None
        if self._state.dismissed_update_version != previous:
            self._persist()

    def has_seen(self, version: str) -> bool:
        return self._state.last_seen_version == version

    def mark_seen(self, version: str) -> None:
        if self._state.last_seen_version != version:
            self._state.last_seen_version = version
            self._persist()

    def available(self, snapshot: UpdateSnapshot) -> UpdateSnapshot | CachedReleaseNotes | None:
        if snapshot.version:
            return snapshot
        if snapshot.state == "current":
            return None
        return self._state.cached_release_notes

    def remember_update(self, snapshot: UpdateSnapshot) -> None:
        existing = self._state.cached_release_notes
        if snapshot.state == "current" and (existing is None or not existing.pending_first_boot):
            if existing is not None:
                self._state.cached_release_notes = None
                self._persist()
            return
        if not snapshot.version or snapshot.state not in ACTIONABLE_UPDATE_STATES:
            return
        pending = existing is not None and existing.version == snapshot.version and existing.pending_first_boot
        self._store_update(snapshot, pending_first_boot=pending)

    def prepare_restart(self, snapshot: UpdateSnapshot) -> None:
        if snapshot.version:
            self._store_update(snapshot, pending_first_boot=True)
        elif self._state.cached_release_notes is not None:
            self._state.cached_release_notes.pending_first_boot = True
            self._persist()

    def _store_update(self, snapshot: UpdateSnapshot, *, pending_first_boot: bool) -> None:
        record = CachedReleaseNotes(
            version=snapshot.version,
            release_notes=snapshot.release_notes,
            release_url=snapshot.release_url,
            latest_version=snapshot.latest_version,
            pending_first_boot=pending_first_boot,
        )
        if self._state.cached_release_notes != record:
            self._state.cached_release_notes = record
            self._persist()

    def store_installed(self, version: str, notes: str, url: str) -> CachedReleaseNotes:
        record = CachedReleaseNotes(version=version, release_notes=notes, release_url=url)
        if self._state.installed_release_notes != record:
            self._state.installed_release_notes = record
            self._persist()
        return record

    def installed(self, current: str) -> CachedReleaseNotes | None:
        installed = self._state.installed_release_notes
        if installed is not None and installed.version == current:
            return installed
        cached = self._state.cached_release_notes
        if cached is not None and cached.version == current:
            return self.store_installed(current, cached.release_notes, cached.release_url)
        return None

    def prepare_first_boot(self, current: str) -> bool:
        """Validate first-boot state without burning `pending_first_boot` until the dialog actually opens."""
        cached = self._state.cached_release_notes
        if cached is None or not cached.pending_first_boot:
            return False
        self.set_dismissed(current, False)
        if not current or current == UNKNOWN_VERSION or cached.version != current:
            # Helper rolled back to another version; clear the stale marker immediately.
            cached.pending_first_boot = False
            self._persist()
            return False
        self.store_installed(current, cached.release_notes, cached.release_url)
        return True

    def complete_first_boot(self, current: str) -> None:
        cached = self._state.cached_release_notes
        if cached is not None and cached.pending_first_boot and cached.version == current:
            cached.pending_first_boot = False
        self.mark_seen(current)
        self._persist()

    def consume_first_boot(self, current: str) -> bool:
        if not self.prepare_first_boot(current):
            return False
        self.complete_first_boot(current)
        return True
