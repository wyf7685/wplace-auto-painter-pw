from collections.abc import Iterator

import pytest

from app.i18n import Lang, lang


@pytest.fixture
def isolated_lang() -> Iterator[Lang]:
    previous = lang.get_language()
    try:
        yield lang
    finally:
        lang.set_language(previous)
