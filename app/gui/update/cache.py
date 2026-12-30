from collections.abc import Callable

lazy from app.version import UNKNOWN_VERSION

lazy from ..state import CachedReleaseNotes, GUIState
lazy from .model import UPDATE_TARGET_STATES, UpdateSnapshot, UpdateState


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

    def available(self, snapshot: UpdateSnapshot) -> UpdateSnapshot | None:
        if snapshot.version:
            return snapshot
        cached = self._state.cached_release_notes
        if snapshot.state is UpdateState.CURRENT or cached is None:
            return None
        return UpdateSnapshot(
            snapshot.state, cached.version, cached.release_notes, cached.latest_version, cached.release_url
        )

    def remember_update(self, snapshot: UpdateSnapshot) -> None:
        if snapshot.state is UpdateState.CURRENT:
            self.forget_update()
            return
        existing = self._state.cached_release_notes
        if not snapshot.version or snapshot.state not in UPDATE_TARGET_STATES:
            return
        pending = existing is not None and existing.version == snapshot.version and existing.pending_first_boot
        self._store_update(snapshot, pending_first_boot=pending)

    def forget_update(self) -> None:
        existing = self._state.cached_release_notes
        if existing is not None and not existing.pending_first_boot:
            self._state.cached_release_notes = None
            self._persist()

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
            installed = self._state.installed_release_notes
            return bool(installed and installed.version == current and installed.pending_first_boot)
        self.set_dismissed(current, False)
        if not current or current == UNKNOWN_VERSION or cached.version != current:
            # Helper rolled back to another version; clear the stale marker immediately.
            cached.pending_first_boot = False
            self._persist()
            return False
        # A concurrent update check can replace cached_release_notes before the window is shown.
        if self._state.installed_release_notes != cached:
            self._state.installed_release_notes = cached.model_copy()
            self._persist()
        return True

    def complete_first_boot(self, current: str) -> None:
        cached = self._state.cached_release_notes
        if cached is not None and cached.pending_first_boot and cached.version == current:
            cached.pending_first_boot = False
        installed = self._state.installed_release_notes
        if installed is not None and installed.version == current:
            installed.pending_first_boot = False
        self._state.last_seen_version = current
        self._persist()
