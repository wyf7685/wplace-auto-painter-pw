import enum
import functools
import sys
import threading
from typing import TYPE_CHECKING

from app.const import APP_ID, APP_NAME_HUMAN_READABLE, assets
from app.log import logger
lazy from app.config import GlobalConfig

if TYPE_CHECKING:
    from windows_toasts import ToastDuration as Duration
else:
    Duration = enum.Enum("Duration", {"Default": "Default", "Short": "short", "Long": "long"})

_AVAILABLE = False
if sys.platform == "win32":
    lazy import winreg

    try:
        import windows_toasts as wt
        import winerror
        from winrt.windows.ui.notifications import NotificationSetting
    except ImportError:
        logger.debug("Windows toast dependencies are unavailable; notifications are disabled")
    else:
        _AVAILABLE, Duration = True, wt.ToastDuration


def _build_toast(title: str, body: str, duration: Duration = Duration.Default) -> wt.Toast:
    omit = not title or title == APP_NAME_HUMAN_READABLE
    fields: list[str | None] = [body] if body and omit else ([title, body] if body else [title])
    return wt.Toast(fields, duration=duration)


@functools.cache
def _warn_setting() -> None:
    logger.warning(f"Failed to get notification setting: {sys.exception()!r}")


@functools.cache
def _ensure_aumid() -> None:
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, f"SOFTWARE\\Classes\\AppUserModelId\\{APP_ID}") as k:
        winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, APP_NAME_HUMAN_READABLE)
        winreg.SetValueEx(k, "IconUri", 0, winreg.REG_SZ, str(assets.icon))


def _get_notification_setting() -> NotificationSetting:
    try:
        return wt.InteractableWindowsToaster(APP_NAME_HUMAN_READABLE, APP_ID).toastNotifier.setting
    except OSError as e:
        if e.winerror in {winerror.ERROR_NOT_FOUND, winerror.HRESULT_FROM_WIN32(winerror.ERROR_NOT_FOUND)}:
            return NotificationSetting.ENABLED
        _warn_setting()
    except Exception:
        _warn_setting()
    return NotificationSetting.DISABLED_BY_MANIFEST


def _disabled() -> bool:
    try:
        _ensure_aumid()
    except Exception:
        logger.opt(exception=True).warning("Failed to register AUMID for toast notifications")
        return True
    return GlobalConfig.load().disable_notifications or _get_notification_setting() != NotificationSetting.ENABLED


def _show(title: str, body: str, duration: Duration, button: str | None = None) -> bool:
    if not _AVAILABLE or _disabled():
        return False
    done, clicked = threading.Event(), False

    def on_act(args: wt.ToastActivatedEventArgs) -> None:
        nonlocal clicked
        clicked = args.arguments == button
        done.set()

    try:
        t = _build_toast(title, body, duration)
        if button is not None:
            t.on_activated, t.on_dismissed = on_act, lambda _: done.set()
            t.AddAction(wt.ToastButton(content=button, arguments=button))
        wt.InteractableWindowsToaster(APP_NAME_HUMAN_READABLE, APP_ID).show_toast(t)
        if button is not None:
            done.wait()
    except Exception:
        logger.opt(exception=True).warning("Failed to show toast notification")
        return False
    return clicked


def notify(title: str, body: str = "", *, duration: Duration = Duration.Default) -> None:
    _show(title, body, duration)


def notify_with_button(
    title: str, body: str = "", *, button: str = "OK", duration: Duration = Duration.Default
) -> bool:
    return _show(title, body, duration, button)


__all__ = ["Duration", "notify", "notify_with_button"]
