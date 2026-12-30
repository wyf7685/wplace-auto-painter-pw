from pathlib import Path

from pydantic import BaseModel, ConfigDict, StrictBool

from app.config import write_document
from app.log import logger
from app.wplace.album import CONFIG_FILE, AlbumConfig
from app.wplace.album.progress import AlbumProgress

from ..runtime import RunMode


class AlbumPreferences(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    run_mode: RunMode = RunMode.PAINT
    guide_dismissed: bool = False
    feedback_enabled: StrictBool = False


class _SnapshotDocument(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    # Validate accounts separately so one damaged record cannot discard the rest.
    users: dict[str, object]


class AlbumFiles:
    """Keep GUI preferences separate from the CLI settings and never create files on read."""

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "events" / CONFIG_FILE.parent.name / CONFIG_FILE.name
        self.preferences = self.path.with_name("gui.json")
        self.snapshots = self.path.with_name("snapshots.json")
        self._snapshots_read_failed = False

    def load_snapshots(self) -> dict[str, AlbumProgress]:
        self._snapshots_read_failed = False
        try:
            document = _SnapshotDocument.model_validate_json(self.snapshots.read_bytes())
        except FileNotFoundError:
            return {}
        except OSError:
            self._snapshots_read_failed = True
            logger.exception("Cannot read album snapshots; disabling cache writes for this session")
            return {}
        except ValueError:
            logger.exception("Ignoring invalid album snapshot document")
            return {}

        snapshots: dict[str, AlbumProgress] = {}
        for identifier, record in document.users.items():
            try:
                snapshots[identifier] = AlbumProgress.model_validate(record)
            except ValueError:
                logger.exception("Ignoring invalid album snapshot record")
        return snapshots

    def save_snapshots(self, snapshots: dict[str, AlbumProgress]) -> None:
        if self._snapshots_read_failed:
            return
        try:
            self.snapshots.parent.mkdir(parents=True, exist_ok=True)
            users = {name: album.model_dump(mode="json") for name, album in snapshots.items()}
            write_document(self.snapshots, {"users": users})
        except OSError:
            logger.exception("Cannot save album snapshots")

    def load(self) -> AlbumConfig:
        return AlbumConfig.model_validate_json(self.path.read_bytes())

    def save(self, config: AlbumConfig) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_document(self.path, config.model_dump(mode="json"))

    def load_preferences(self) -> AlbumPreferences:
        try:
            return AlbumPreferences.model_validate_json(self.preferences.read_bytes())
        except FileNotFoundError:
            return AlbumPreferences()
        except OSError, ValueError:
            logger.exception("Cannot load album GUI preferences; using defaults")
            return AlbumPreferences()

    def save_preferences(self, preferences: AlbumPreferences) -> None:
        self.preferences.parent.mkdir(parents=True, exist_ok=True)
        write_document(self.preferences, preferences.model_dump(mode="json"))

    def load_mode(self) -> RunMode:
        return self.load_preferences().run_mode

    def save_mode(self, mode: RunMode) -> None:
        preferences = self.load_preferences().model_copy(update={"run_mode": mode})
        self.save_preferences(preferences)
