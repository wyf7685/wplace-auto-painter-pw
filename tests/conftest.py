import pytest

from app.i18n import lang
from app.log.setup import file_id, logger

logger.remove(file_id)


@pytest.fixture(scope="session", autouse=True)
def initialize_language() -> None:
    lang.set_language(None)
