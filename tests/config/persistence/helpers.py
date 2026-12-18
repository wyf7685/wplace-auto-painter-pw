import binascii
import struct
import zlib
from pathlib import Path

import pytest

from app.gui.config.persistence import SaveRequest, SaveResult, save_session
from app.gui.config.session import ConfigEditSession


def make_png(width: int = 2, height: int = 2, color: tuple[int, int, int, int] = (12, 34, 56, 255)) -> bytes:
    def chunk(name: bytes, content: bytes) -> bytes:
        body = name + content
        return struct.pack(">I", len(content)) + body + struct.pack(">I", binascii.crc32(body) & 0xFFFFFFFF)

    scanline = b"\x00" + bytes(color) * width
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(scanline * height))
        + chunk(b"IEND", b"")
    )


def make_session(
    *,
    file_id: str,
    source: Path | None = None,
    identifier: str = "persist-user",
    selected_area: tuple[int, int, int, int] | None = None,
) -> ConfigEditSession:
    session = ConfigEditSession()
    user = session.add_user()
    session.set_value(user.key, ("identifier",), identifier)
    session.set_value(user.key, ("credentials", "token"), "not-a-real-token")
    session.set_value(user.key, ("template", "file_id"), file_id)
    if source is not None:
        session.set_value(user.key, ("_template_source",), str(source))
    if selected_area is not None:
        session.set_value(user.key, ("selected_area",), ",".join(str(value) for value in selected_area))
    return session


def save_all(session: ConfigEditSession, config_file: Path, templates_dir: Path) -> SaveResult:
    return save_session(
        session.snapshot(),
        request=SaveRequest.resolve(session, "all"),
        global_file=config_file.parent / "global.json",
        users_file=config_file,
        templates_dir=templates_dir,
    )


def symlink_to(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating symbolic links requires Windows privileges.")
        raise
