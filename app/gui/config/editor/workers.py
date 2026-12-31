from pathlib import Path
from typing import override

from PySide6.QtCore import QObject, QThread

from app.config import read_global_document, read_users_document
from app.i18n import tr_lazy
from app.log import logger

from ..persistence import SaveRequest, SaveResult, save_session
from ..sections import Section
from ..session import ConfigEditSession, SaveSnapshot
from ..validation import ValidationIssue, validate_globals, validate_users


class ConfigLoadThread(QThread):
    def __init__(
        self,
        *,
        global_file: Path,
        users_file: Path,
        templates_dir: Path,
        sections: tuple[Section, ...],
        startup: bool,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.global_file = global_file
        self.users_file = users_file
        self.templates_dir = templates_dir
        self.sections = sections
        self.startup = startup
        self.session = ConfigEditSession()
        self.loaded: list[Section] = []
        self.issues: list[ValidationIssue] = []

    @override
    def run(self) -> None:
        for section in self.sections:
            try:
                if section is Section.GLOBAL:
                    self.session.replace_globals(read_global_document(self.global_file))
                    self.issues.extend(validate_globals(self.session).issues)
                else:
                    document = read_users_document(
                        self.users_file, startup_templates_dir=self.templates_dir if self.startup else None
                    )
                    self.session.replace_users(document)
                    self.issues.extend(validate_users(self.session).issues)
                self.loaded.append(section)
            except Exception:
                logger.exception("Failed to read GUI configuration; section={}", section)


class ConfigSaveThread(QThread):
    def __init__(
        self,
        snapshot: SaveSnapshot,
        request: SaveRequest,
        *,
        global_file: Path,
        users_file: Path,
        templates_dir: Path,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.snapshot = snapshot
        self.request = request
        self.global_file = global_file
        self.users_file = users_file
        self.templates_dir = templates_dir
        self.result: SaveResult | None = None

    @override
    def run(self) -> None:
        try:
            self.result = save_session(
                self.snapshot,
                global_file=self.global_file,
                users_file=self.users_file,
                templates_dir=self.templates_dir,
                request=self.request,
            )
        except Exception:
            logger.exception("Unexpected configuration save failure; scope={}", self.request.intent)
            self.result = SaveResult((ValidationIssue(None, (), tr_lazy("config.save.unexpected_failure")),))
