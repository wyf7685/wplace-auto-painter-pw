lazy from app.version import UNKNOWN_VERSION

lazy from ..state import CachedReleaseNotes, GUIState
lazy from .model import UpdateSnapshot


class ReleaseNotesCache:
    def __init__(self, state: GUIState | None = None) -> None:
        self._state = state if state is not None else GUIState.load()

    @property
    def dismissed_version(self) -> str | None:
        return self._state.dismissed_update_version

    def set_dismissed(self, version: str, checked: bool) -> None:
        if checked:
            self._state.dismissed_update_version = version
        elif self.dismissed_version == version:
            self._state.dismissed_update_version = None

    def has_seen(self, version: str) -> bool:
        return self._state.last_seen_version == version

    def mark_seen(self, version: str) -> None:
        self._state.last_seen_version = version

    def available(self, snapshot: UpdateSnapshot) -> UpdateSnapshot | CachedReleaseNotes | None:
        return snapshot if snapshot.version else self._state.cached_release_notes

    def remember_update(self, snapshot: UpdateSnapshot) -> None:
        if not snapshot.version or snapshot.state not in {"available", "downloading", "ready", "applying"}:
            return
        existing = self._state.cached_release_notes
        pending = existing is not None and existing.version == snapshot.version and existing.pending_first_boot
        self._store_update(snapshot, pending_first_boot=pending)

    def prepare_restart(self, snapshot: UpdateSnapshot) -> None:
        if snapshot.version:
            self._store_update(snapshot, pending_first_boot=True)
        elif self._state.cached_release_notes is not None:
            self._state.cached_release_notes.pending_first_boot = True

    def _store_update(self, snapshot: UpdateSnapshot, *, pending_first_boot: bool) -> None:
        self._state.cached_release_notes = CachedReleaseNotes(
            version=snapshot.version,
            release_notes=snapshot.release_notes,
            release_url=snapshot.release_url,
            latest_version=snapshot.latest_version,
            pending_first_boot=pending_first_boot,
        )

    def store_installed(self, version: str, notes: str, url: str) -> CachedReleaseNotes:
        record = CachedReleaseNotes(version=version, release_notes=notes, release_url=url)
        self._state.installed_release_notes = record
        return record

    def installed(self, current: str) -> CachedReleaseNotes | None:
        installed = self._state.installed_release_notes
        if installed is not None and installed.version == current:
            return installed
        cached = self._state.cached_release_notes
        if cached is not None and cached.version == current:
            return self.store_installed(current, cached.release_notes, cached.release_url)
        return None

    def consume_first_boot(self, current: str) -> bool:
        cached = self._state.cached_release_notes
        if cached is None or not cached.pending_first_boot:
            return False
        # Consume the marker even if the helper rolled back to another version.
        cached.pending_first_boot = False
        self.set_dismissed(current, False)
        if not current or current == UNKNOWN_VERSION or cached.version != current:
            return False
        self.mark_seen(current)
        self.store_installed(current, cached.release_notes, cached.release_url)
        return True
