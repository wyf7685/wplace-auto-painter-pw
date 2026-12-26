from pathlib import Path

from pydantic import BaseModel, ConfigDict

from app.config import write_document
from app.log import logger
from app.wplace.album import CONFIG_FILE, AlbumConfig

from ..runtime import RunMode


class AlbumPreferences(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    run_mode: RunMode = "paint"


class AlbumFiles:
    """Keep GUI preferences separate from the CLI settings and never create files on read."""

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "events" / CONFIG_FILE.parent.name / CONFIG_FILE.name
        self.preferences = self.path.with_name("gui.json")

    def load(self) -> AlbumConfig:
        return AlbumConfig.model_validate_json(self.path.read_bytes())

    def save(self, config: AlbumConfig) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_document(self.path, config.model_dump(mode="json"))

    def load_mode(self) -> RunMode:
        try:
            return AlbumPreferences.model_validate_json(self.preferences.read_bytes()).run_mode
        except FileNotFoundError:
            return "paint"
        except OSError, ValueError:
            logger.exception("Cannot load album GUI preferences; using paint mode")
            return "paint"

    def save_mode(self, mode: RunMode) -> None:
        try:
            self.preferences.parent.mkdir(parents=True, exist_ok=True)
            write_document(self.preferences, AlbumPreferences(run_mode=mode).model_dump(mode="json"))
        except OSError:
            logger.exception("Cannot save album GUI preferences")
