from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
lazy from pydantic import ValidationError

lazy from app.config import write_document, write_temp_bytes
lazy from app.log import logger


class MainWindowState(BaseModel):
    top_left: tuple[int, int] | None = None
    size: tuple[int, int] | None = None
    sidebar_expanded: bool = False


class CachedReleaseNotes(BaseModel):
    version: str
    release_notes: str
    release_url: str = ""
    latest_version: str = ""
    pending_first_boot: bool = False


class GUIState(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    main_window: MainWindowState = Field(default_factory=MainWindowState)
    dismissed_update_version: str | None = None
    last_seen_version: str | None = None
    cached_release_notes: CachedReleaseNotes | None = None
    installed_release_notes: CachedReleaseNotes | None = None


class GUIStateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._read_failed = False
        self._invalid: bytes | None = None

    def load(self) -> GUIState:
        self._read_failed = False
        self._invalid = None
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return GUIState()
        except OSError:
            self._read_failed = True
            logger.exception("Cannot read GUI state; disabling writes for this session; state_file={!s}", self.path)
            return GUIState()
        try:
            return GUIState.model_validate_json(raw)
        except ValidationError:
            self._invalid = raw
            logger.exception("Invalid GUI state; restoring defaults; state_file={!s}", self.path)
            return GUIState()

    def save(self, state: GUIState) -> None:
        if self._read_failed:
            return
        if self._invalid is not None:
            # Keep the original bytes before replacing an incompatible or damaged document.
            backup = write_temp_bytes(
                self.path.parent, prefix=f"{self.path.name}.", suffix=".bak", data=self._invalid, fsync=True
            )
            self._invalid = None
            logger.warning("Preserved invalid GUI state at {!s}", backup)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_document(self.path, state.model_dump(mode="json"))
