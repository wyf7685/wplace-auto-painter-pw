from pathlib import Path

from pydantic import BaseModel, ConfigDict, OnErrorOmit

from app.wplace.progress import PaintResources
lazy from app.config import write_document
lazy from app.log import logger

type History = dict[str, PaintResources]


class _SnapshotDocument(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    users: dict[str, OnErrorOmit[PaintResources]]


def load_snapshots(path: Path) -> History | None:
    """Only an unreadable file forbids subsequent writes; malformed records are disposable."""
    try:
        return _SnapshotDocument.model_validate_json(path.read_bytes(), strict=True).users
    except FileNotFoundError:
        return {}
    except OSError:
        logger.exception("Cannot read paint snapshots; disabling cache writes for this session")
        return None
    except ValueError:
        logger.exception("Ignoring invalid paint snapshot document")
        return {}


def save_snapshots(path: Path, history: History) -> None:
    try:
        users = {name: value.model_dump(mode="json", by_alias=True) for name, value in history.items()}
        write_document(path, {"users": users})
    except OSError, ValueError:
        logger.exception("Cannot save paint snapshots")
