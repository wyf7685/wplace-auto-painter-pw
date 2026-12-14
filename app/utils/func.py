import datetime as dt
import functools
import re
from typing import TYPE_CHECKING, Any, cast
lazy import base64
lazy import json
lazy import shutil
lazy import subprocess
lazy import sys
lazy from collections.abc import Callable, Coroutine, Generator

lazy import anyio
lazy from bot7685_ext.wplace import template_dimensions, template_thumbnail_rgba

lazy from app.log import escape_tag, logger

type AsyncCallable[**P, R] = Callable[P, Coroutine[None, None, R]]
_URL_CRED_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@]+@")


def redact_url_credentials(text: str) -> str:
    return _URL_CRED_RE.sub(r"\1***@", text)


def subprocess_options() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": si, "creationflags": subprocess.CREATE_NO_WINDOW}


def with_semaphore[**P, R](initial_value: int) -> Callable[[AsyncCallable[P, R]], AsyncCallable[P, R]]:
    def decorator(func: AsyncCallable[P, R]) -> AsyncCallable[P, R]:
        sem = anyio.Semaphore(initial_value)

        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            async with sem:
                return await func(*args, **kwargs)

        return wrapper

    return decorator


def is_token_expired(token: str, ahead_secs: int = 60) -> bool:
    def ts(val: object) -> dt.datetime:
        if isinstance(val, bool) or not isinstance(val, (int, str)):
            raise TypeError("invalid timestamp")
        return dt.datetime.fromtimestamp(int(val), dt.UTC)

    try:
        _, p, _ = token.split(".")
        d = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)).decode())
        ok = isinstance(d, dict) and not isinstance(d.get("userId"), bool) and isinstance(d.get("userId"), int)
        if not (ok and isinstance(d.get("sessionId"), str) and isinstance(d.get("iss"), str)):
            return True
        ts(d.get("iat"))
        return (ts(d.get("exp")) - dt.datetime.now(dt.UTC)).total_seconds() < ahead_secs
    except Exception:
        return True


class LoggerWrapper:
    def __init__(self, name: str) -> None:
        self.logger_name = escape_tag(name)

    def _emit(self, level: str, msg: str, *, exc: bool = False) -> None:
        logger.opt(colors=True, exception=exc, depth=1).log(level, f"<lm>{self.logger_name}</lm> | {msg}")

    debug = functools.partialmethod(_emit, "DEBUG")
    info = functools.partialmethod(_emit, "INFO")
    success = functools.partialmethod(_emit, "SUCCESS")
    warning = functools.partialmethod(_emit, "WARNING")
    error = functools.partialmethod(_emit, "ERROR")
    exception = functools.partialmethod(_emit, "ERROR", exc=True)


def logger_wrapper(name: str, /) -> LoggerWrapper:
    return LoggerWrapper(name)


def flatten_exception_group[T: BaseException](exc: BaseExceptionGroup[T] | T) -> Generator[T]:
    if not isinstance(exc, BaseExceptionGroup):
        yield exc
        return
    if TYPE_CHECKING:
        exc = cast("BaseExceptionGroup[T]", exc)
    for child in exc.exceptions:
        yield from flatten_exception_group(child)


async def draw_ansi(
    image_bytes: bytes,
    write_line: Callable[[str], object],
    prefix_length: int = 0,
    *,
    template_crop: tuple[int, int, int, int] | None = None,
) -> None:
    w, h = template_crop[2:] if template_crop is not None else template_dimensions(image_bytes)
    cols, rows = shutil.get_terminal_size()
    cols, r = max(1, cols - prefix_length), max(1, rows - 1)
    sz = (cols, max(1, int(h / w * cols * 0.55))) if w / cols > h / r * 0.55 else (max(1, int(w / h * r / 0.55)), r)
    px = await template_thumbnail_rgba(image_bytes, sz, template_crop=template_crop)
    tw, th = sz
    for y in range(th):
        b = y * tw * 4
        line = "".join(
            f"<fg #{px[b + i]:02x}{px[b + i + 1]:02x}{px[b + i + 2]:02x}>█</>" if px[b + i + 3] else " "
            for i in range(0, tw * 4, 4)
        )
        write_line(line)
