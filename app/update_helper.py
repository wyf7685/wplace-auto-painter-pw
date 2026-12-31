import contextlib
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ERROR_INVALID_PARAMETER = 87
WAIT_TIMEOUT = 258
WAIT_FAILED = 0xFFFFFFFF
SYNCHRONIZE = 0x00100000
MOVE_RETRY_TIMEOUT = 30.0
POLL_INTERVAL = 0.2
_WINDOWS_RESERVED_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$", re.IGNORECASE)


@dataclass(frozen=True)
class UpdatePlan:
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


def _require(data: dict[str, Any], name: str, expected: type[Any]) -> Any:
    value = data.get(name)
    if not isinstance(value, expected):
        raise TypeError(f"Invalid update plan field: {name}")
    return value


def _is_safe_managed_entry(entry: str) -> bool:
    if (
        not entry
        or entry.lower() in {".", "..", "data", "logs"}
        or entry.rstrip(" .") != entry
        or any(sep in entry for sep in ("/", "\\", ":", "\x00"))
        or _WINDOWS_RESERVED_RE.match(entry) is not None
        or Path(entry).name != entry
    ):
        return False
    return not any(ord(ch) < 0x20 for ch in entry)


def _validate_entries(value: Any, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"Invalid update plan field: {name}")

    entries: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not _is_safe_managed_entry(entry):
            raise ValueError(f"Unsafe managed entry: {entry!r}")
        entries.append(entry)
    return tuple(dict.fromkeys(entries))


def load_plan(path: Path) -> UpdatePlan:
    data = json.loads(path.read_text("utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("Unsupported update plan schema")

    helper_dir = Path(sys.executable).resolve().parent
    install_dir = Path(_require(data, "install_dir", str)).resolve()
    updates_dir = install_dir / "data" / "updates"
    if helper_dir != updates_dir:
        raise ValueError(f"Update helper is outside the expected directory: {helper_dir}")

    staging_dir = Path(_require(data, "staging_dir", str)).resolve()
    backup_dir = Path(_require(data, "backup_dir", str)).resolve()
    ready_file = Path(_require(data, "ready_file", str)).resolve()
    log_file = Path(_require(data, "log_file", str)).resolve()
    # Cleanup owns only the transaction containing this plan, never the updates directory itself.
    transaction = path.resolve().parent
    if (
        transaction.parent != updates_dir
        or staging_dir.parent != transaction / "staging"
        or backup_dir != transaction / "backup"
        or ready_file != transaction / "ready"
        or log_file != updates_dir / "updater.log"
    ):
        raise ValueError("Invalid update transaction layout")

    parent_pid = _require(data, "parent_pid", int)
    readiness_timeout = data.get("readiness_timeout", 45.0)
    if (
        isinstance(parent_pid, bool)
        or parent_pid <= 0
        or isinstance(readiness_timeout, bool)
        or not isinstance(readiness_timeout, int | float)
        or readiness_timeout <= 0
    ):
        raise ValueError("Invalid update process settings")

    executable = _require(data, "executable", str)
    old_entries = _validate_entries(data.get("old_managed_entries"), "old_managed_entries")
    new_entries = _validate_entries(data.get("new_managed_entries"), "new_managed_entries")
    if executable not in new_entries:
        raise ValueError("Executable is not managed by the new package")

    return UpdatePlan(
        parent_pid=parent_pid,
        install_dir=install_dir,
        staging_dir=staging_dir,
        backup_dir=backup_dir,
        executable=executable,
        ready_file=ready_file,
        log_file=log_file,
        old_managed_entries=old_entries,
        new_managed_entries=new_entries,
        readiness_timeout=float(readiness_timeout),
    )


def write_log(plan: UpdatePlan, message: str) -> None:
    # Diagnostics must not prevent activation or recovery, even when the disk is full.
    with contextlib.suppress(OSError):
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with plan.log_file.open("a", encoding="utf-8") as file:
            file.write(f"{timestamp} {message}\n")


def wait_for_process_exit(pid: int, timeout: float) -> None:
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            if error == ERROR_INVALID_PARAMETER:
                return
            raise ctypes.WinError(error)
        try:
            result = kernel32.WaitForSingleObject(handle, int(timeout * 1000))
            if result == WAIT_TIMEOUT:
                raise TimeoutError(f"Process {pid} did not exit in time")
            if result == WAIT_FAILED:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel32.CloseHandle(handle)
        return

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        time.sleep(POLL_INTERVAL)
    raise TimeoutError(f"Process {pid} did not exit in time")


def retry_file_operation(action: Callable[[], object], *, timeout: float = MOVE_RETRY_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            action()
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(POLL_INTERVAL)
        else:
            return


def remove_path(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_dir() and not path.is_symlink():
        retry_file_operation(lambda: shutil.rmtree(path))
    else:
        retry_file_operation(path.unlink)


def move_path(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    retry_file_operation(lambda: source.replace(destination))


def _validate_payload(plan: UpdatePlan) -> None:
    for entry in plan.new_managed_entries:
        source = plan.staging_dir / entry
        if not source.exists():
            raise FileNotFoundError(f"Staged package entry is missing: {source}")

    old_entries = set(plan.old_managed_entries)
    for entry in plan.new_managed_entries:
        destination = plan.install_dir / entry
        if entry not in old_entries and (destination.exists() or destination.is_symlink()):
            raise FileExistsError(f"Unmanaged install entry would be overwritten: {destination}")


def _terminate(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=10)
    except OSError, subprocess.TimeoutExpired:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def _wait_until_ready(process: subprocess.Popen[bytes], ready_file: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ready_file.is_file():
            return
        if process.poll() is not None:
            raise RuntimeError(f"Updated application exited with code {process.returncode}")
        time.sleep(POLL_INTERVAL)
    raise TimeoutError("Updated application did not report readiness")


def _restore_backup(plan: UpdatePlan, activated_entries: Iterable[str]) -> None:
    for entry in reversed(tuple(activated_entries)):
        remove_path(plan.install_dir / entry)

    for entry in plan.old_managed_entries:
        backup = plan.backup_dir / entry
        if backup.exists() or backup.is_symlink():
            move_path(backup, plan.install_dir / entry)


def _launch(executable: Path, *args: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(  # noqa: S603
        [str(executable), *args],
        cwd=executable.parent,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _begin_update(plan: UpdatePlan) -> None:
    write_log(plan, f"Waiting for parent process {plan.parent_pid}")
    parent_exited = False
    try:
        wait_for_process_exit(plan.parent_pid, timeout=60.0)
        parent_exited = True
        plan.backup_dir.mkdir()
    except OSError:
        # A previous attempt may have left a mixed installation. Only ENOENT proves the backup is absent.
        try:
            plan.backup_dir.lstat()
        except FileNotFoundError:
            if parent_exited:
                _launch(plan.install_dir / plan.executable)
            remove_path(plan.backup_dir.parent)
        raise


def apply_update(plan: UpdatePlan) -> None:
    _begin_update(plan)
    transaction = plan.backup_dir.parent
    activated: list[str] = []
    new_process: subprocess.Popen[bytes] | None = None
    try:
        _validate_payload(plan)
        plan.ready_file.unlink(missing_ok=True)
        for entry in plan.old_managed_entries:
            source = plan.install_dir / entry
            if source.exists() or source.is_symlink():
                move_path(source, plan.backup_dir / entry)

        for entry in plan.new_managed_entries:
            move_path(plan.staging_dir / entry, plan.install_dir / entry)
            activated.append(entry)

        executable = plan.install_dir / plan.executable
        write_log(plan, f"Launching updated application: {executable}")
        new_process = _launch(executable, "--update-ready-file", str(plan.ready_file))
        _wait_until_ready(new_process, plan.ready_file, plan.readiness_timeout)
    except Exception:
        if new_process is not None:
            try:
                _terminate(new_process)
            except OSError, subprocess.TimeoutExpired:
                # Never replace files underneath a process that may still be running.
                if new_process.poll() is None:
                    write_log(plan, "Updated application is still running; leaving installation and backup intact")
                    raise
        write_log(plan, "Update failed; restoring previous version")
        _restore_backup(plan, activated)
        old_executable = plan.install_dir / plan.executable
        if old_executable.is_file():
            _launch(old_executable)
            # Refuse recursive cleanup if any backup entry was not restored.
            plan.backup_dir.rmdir()
            remove_path(transaction)
        raise

    write_log(plan, "Updated application reported readiness")
    remove_path(transaction)


def main() -> int:
    if len(sys.argv) != 2:
        return 2

    helper_dir = Path(sys.executable).resolve().parent
    plan: UpdatePlan | None = None
    try:
        # The plan stays with the transaction if recovery cannot safely finish.
        plan = load_plan(Path(sys.argv[1]).resolve())
        apply_update(plan)
    except Exception as exc:
        try:
            fallback_log = plan.log_file if plan is not None else helper_dir / "updater.log"
            fallback_log.parent.mkdir(parents=True, exist_ok=True)
            with fallback_log.open("a", encoding="utf-8") as file:
                file.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} helper failed: {exc!r}\n")
        except Exception as log_exc:
            sys.stderr.write(f"Cannot write updater failure log: {log_exc!r}\n")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
