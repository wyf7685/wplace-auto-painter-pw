import errno
import os
from pathlib import Path

import pytest


@pytest.fixture(params=[True, False], ids=["link", "fallback"])
def publication(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    def unsupported(_stage: Path, _destination: Path) -> None:
        raise OSError(errno.ENOTSUP, "Hard links unavailable")

    if not request.param:
        monkeypatch.setattr(os, "link", unsupported)
