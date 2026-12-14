lazy from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
lazy from pydantic import ValidationError

lazy from app.config_storage import write_document
lazy from app.log import logger


class MainWindowState(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    top_left: tuple[int, int] | None = None
    size: tuple[int, int] | None = None


class CachedReleaseNotes(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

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
        self.load_failed = False

    def load(self) -> GUIState:
        try:
            state = GUIState.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            self.load_failed = False
            return GUIState()
        except OSError, ValidationError:
            self.load_failed = True
            logger.exception("Failed to load GUI state; state_file={!s}; restoring defaults in memory", self.path)
            return GUIState()
        self.load_failed = False
        return state

    def save(self, state: GUIState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_document(self.path, state.model_dump(mode="json"))
        self.load_failed = False
