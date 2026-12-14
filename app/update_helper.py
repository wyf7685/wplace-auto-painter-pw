import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any, NamedTuple

WAIT_TIMEOUT, WAIT_FAILED, SYNCHRONIZE, MOVE_RETRY_TIMEOUT, POLL_INTERVAL = 258, 0xFFFFFFFF, 0x100000, 30.0, 0.2
_WIN_RES = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$", re.IGNORECASE)


class UpdatePlan(NamedTuple):
    parent_pid: int
    install_dir: Path
    staging_dir: Path
    backup_dir: Path
    executable: str
    ready_file: Path
    log_file: Path
    old_managed_entries: tuple[str, ...]
    new_managed_entries: tuple[str, ...]
    readiness_timeout: float


def load_plan(path: Path) -> UpdatePlan:
    if not isinstance(data := json.loads(path.read_text("utf-8")), dict) or data.get("schema_version") != 1:
        raise ValueError("Unsupported update plan schema")

    def req(name: str, typ: type[Any]) -> Any:
        if not isinstance(v := data.get(name), typ):
            raise TypeError(f"Invalid update plan field: {name}")
        return v

    def entries(name: str) -> tuple[str, ...]:
        if not isinstance(val := data.get(name), list) or not val:
            raise ValueError(f"Invalid update plan field: {name}")
        for e in val:
            if not isinstance(e, str) or not e or e.lower() in {".", "..", "data", "logs"} or e.rstrip(" .") != e:
                raise ValueError(f"Unsafe managed entry: {e!r}")
            if _WIN_RES.match(e) or Path(e).name != e or any(c in "/\\:" or ord(c) < 0x20 for c in e):
                raise ValueError(f"Unsafe managed entry: {e!r}")
        return tuple(dict.fromkeys(val))

    hdir, install_dir = Path(sys.executable).resolve().parent, Path(req("install_dir", str)).resolve()
    if hdir != (updates_dir := install_dir / "data" / "updates"):
        raise ValueError(f"Update helper is outside the expected directory: {hdir}")
    s, b, r, log = (Path(req(k, str)).resolve() for k in ("staging_dir", "backup_dir", "ready_file", "log_file"))
    if any(not c.is_relative_to(updates_dir) for c in (s, b, r, log, path.resolve())):
        raise ValueError("Update path is outside the update directory")
    pid, t = req("parent_pid", int), data.get("readiness_timeout", 45.0)
    if isinstance(pid, bool) or pid <= 0 or isinstance(t, bool) or not isinstance(t, int | float) or t <= 0:
        raise ValueError("Invalid update process settings")
    exe, old_e = req("executable", str), entries("old_managed_entries")
    if exe not in (new_e := entries("new_managed_entries")):
        raise ValueError("Executable is not managed by the new package")
    return UpdatePlan(pid, install_dir, s, b, exe, r, log, old_e, new_e, float(t))


def _log(log_file: Path, msg: str) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with log_file.open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


def wait_for_process_exit(pid: int, timeout: float) -> None:
    if sys.platform == "win32":
        k, dw, hd = ctypes.WinDLL("kernel32", use_last_error=True), wintypes.DWORD, wintypes.HANDLE
        k.OpenProcess.argtypes, k.OpenProcess.restype = [dw, wintypes.BOOL, dw], hd
        k.WaitForSingleObject.argtypes, k.WaitForSingleObject.restype = [hd, dw], dw
        k.CloseHandle.argtypes, k.CloseHandle.restype = [hd], wintypes.BOOL
        if h := k.OpenProcess(SYNCHRONIZE, False, pid):
            try:
                if (res := k.WaitForSingleObject(h, int(timeout * 1000))) == WAIT_TIMEOUT:
                    raise TimeoutError(f"Process {pid} did not exit in time")
                if res == WAIT_FAILED:
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                k.CloseHandle(h)
        return
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError, PermissionError:
            return
        time.sleep(POLL_INTERVAL)
    raise TimeoutError(f"Process {pid} did not exit in time")


def _terminate(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _wait_until_ready(proc: subprocess.Popen[bytes], ready_file: Path, timeout: float) -> None:
    end = time.monotonic() + timeout
    while not ready_file.is_file():
        if proc.poll() is not None:
            raise RuntimeError(f"Updated application exited with code {proc.returncode}")
        if time.monotonic() >= end:
            raise TimeoutError("Updated application did not report readiness")
        time.sleep(POLL_INTERVAL)


def _launch(exe: Path, *args: str) -> subprocess.Popen[bytes]:
    n = subprocess.DEVNULL
    return subprocess.Popen([str(exe), *args], cwd=exe.parent, stdin=n, stdout=n, stderr=n)  # noqa: S603


def apply_update(plan: UpdatePlan) -> None:
    def retry_io(action: Callable[[], object]) -> None:
        end = time.monotonic() + MOVE_RETRY_TIMEOUT
        while True:
            try:
                action()
                break
            except OSError:
                if time.monotonic() >= end:
                    raise
                time.sleep(POLL_INTERVAL)

    def rm(path: Path) -> None:
        if path.exists() or path.is_symlink():
            retry_io((lambda: shutil.rmtree(path)) if path.is_dir() and not path.is_symlink() else path.unlink)

    def mv(src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        retry_io(lambda: src.replace(dst))

    _log(plan.log_file, f"Waiting for parent process {plan.parent_pid}")
    wait_for_process_exit(plan.parent_pid, timeout=60.0)
    old_set = {e.lower() for e in plan.old_managed_entries}
    for e in plan.new_managed_entries:
        if not (plan.staging_dir / e).exists():
            raise FileNotFoundError(f"Staged package entry is missing: {plan.staging_dir / e}")
        if (dst := plan.install_dir / e).exists() and e.lower() not in old_set:
            raise FileExistsError(f"Unmanaged install entry would be overwritten: {dst}")
    rm(plan.backup_dir)
    plan.backup_dir.mkdir(parents=True)
    plan.ready_file.unlink(missing_ok=True)
    activated: list[str] = []
    proc: subprocess.Popen[bytes] | None = None
    try:
        for e in plan.old_managed_entries:
            if (src := plan.install_dir / e).exists() or src.is_symlink():
                mv(src, plan.backup_dir / e)
        for e in plan.new_managed_entries:
            mv(plan.staging_dir / e, plan.install_dir / e)
            activated.append(e)
        _log(plan.log_file, f"Launching updated application: {(exe := plan.install_dir / plan.executable)}")
        proc = _launch(exe, "--update-ready-file", str(plan.ready_file))
        _wait_until_ready(proc, plan.ready_file, plan.readiness_timeout)
    except Exception:
        _log(plan.log_file, "Update failed; restoring previous version")
        if proc is not None:
            _terminate(proc)
        for e in reversed(activated):
            rm(plan.install_dir / e)
        for e in plan.old_managed_entries:
            if (b := plan.backup_dir / e).exists() or b.is_symlink():
                mv(b, plan.install_dir / e)
        if (old_exe := plan.install_dir / plan.executable).is_file():
            _launch(old_exe)
        raise
    _log(plan.log_file, "Updated application reported readiness")
    for p in (plan.backup_dir, plan.ready_file, plan.staging_dir.parent.parent):
        rm(p)


def main() -> int:
    if len(sys.argv) != 2:
        return 2
    raw, pp, hdir = (r := Path(sys.argv[1])), r.resolve(), Path(sys.executable).resolve().parent
    plan: UpdatePlan | None = None
    owns = not raw.is_symlink() and pp.name == "update-plan.json" and pp.parent.parent == hdir
    try:
        apply_update(plan := load_plan(pp))
    except Exception as exc:
        try:
            _log(plan.log_file if plan else hdir / "updater.log", f"helper failed: {exc!r}")
        except Exception as le:
            sys.stderr.write(f"Cannot write updater failure log: {le!r}\n")
        return 1
    finally:
        if owns or plan is not None:
            pp.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
