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
    def __init__(self, *, sections: tuple[Section, ...], startup: bool, parent: QObject | None = None) -> None:
        super().__init__(parent)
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
                    self.session.replace_globals(read_global_document())
                    self.issues.extend(validate_globals(self.session).issues)
                else:
                    self.session.replace_users(read_users_document(startup=self.startup))
                    self.issues.extend(validate_users(self.session).issues)
                self.loaded.append(section)
            except Exception:
                logger.exception("Failed to read GUI configuration; section={}", section)


class ConfigSaveThread(QThread):
    def __init__(self, snapshot: SaveSnapshot, request: SaveRequest, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.snapshot = snapshot
        self.request = request
        self.result: SaveResult | None = None

    @override
    def run(self) -> None:
        try:
            self.result = save_session(self.snapshot, request=self.request)
        except Exception:
            logger.exception("Unexpected configuration save failure; scope={}", self.request.intent)
            self.result = SaveResult((ValidationIssue(None, (), tr_lazy("config.save.unexpected_failure")),))
