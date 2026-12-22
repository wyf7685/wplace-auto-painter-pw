import sys
from typing import TYPE_CHECKING, NotRequired, TypedDict
lazy import subprocess

if TYPE_CHECKING:

    class _SubprocessOptions(TypedDict):
        startupinfo: NotRequired[subprocess.STARTUPINFO]
        creationflags: NotRequired[int]


def subprocess_options() -> _SubprocessOptions:
    if sys.platform != "win32":
        return {}

    # Hide spawned console windows when packaged with PyInstaller console=False on Windows.
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": startupinfo, "creationflags": subprocess.CREATE_NO_WINDOW}
