import pytest

from app.i18n import lang


@pytest.fixture(scope="session", autouse=True)
def initialize_language() -> None:
    lang.set_language(None)
