"""Windows toast notification helpers backed by windows_toasts.

Public helpers are no-ops when windows_toasts is unavailable, including on
non-Windows platforms. Both notification types use the application's registered
AUMID so Windows can associate them with the configured display name and icon.
``InteractableWindowsToaster`` is used for both fire-and-forget notifications
and notifications with action buttons because activation callbacks require a
recognised AUMID.
"""

import enum
import functools
import sys
import threading
from typing import TYPE_CHECKING

from app.const import APP_ID, APP_NAME_HUMAN_READABLE
from app.log import logger
lazy from app import assets
lazy from app.config import GlobalConfig

if TYPE_CHECKING:
    from windows_toasts import ToastDuration as Duration

else:

    class Duration(enum.Enum):
        """
        Possible values for duration to display toast for
        """

        Default = "Default"
        Short = "short"
        Long = "long"


_WINDOWS_TOASTS_AVAILABLE = False
if sys.platform == "win32":
    lazy import winreg

    try:
        import winerror
        from windows_toasts import (
            InteractableWindowsToaster,
            Toast,
            ToastActivatedEventArgs,
            ToastButton,
            ToastDuration,
        )
        from winrt.windows.ui.notifications import NotificationSetting
    except ImportError:
        logger.debug("Windows toast dependencies are unavailable; notifications are disabled")
    else:
        _WINDOWS_TOASTS_AVAILABLE = True


if _WINDOWS_TOASTS_AVAILABLE:
    Duration = ToastDuration

    # ── Internal helpers ───────────────────────────────────────────────────────────

    def _build_toast(title: str, body: str, duration: ToastDuration = ToastDuration.Default) -> Toast:
        """Construct a toast without repeating the app identity rendered by Windows."""
        text_fields: list[str | None]
        if body and (not title or title == APP_NAME_HUMAN_READABLE):
            text_fields = [body]
        elif body:
            text_fields = [title, body]
        else:
            text_fields = [title]

        return Toast(text_fields, duration=duration)

    @functools.cache
    def _warn_failed_get_setting() -> None:
        logger.warning(f"Failed to get notification setting: {sys.exception()!r}")

    def _get_notification_setting() -> NotificationSetting:
        try:
            toaster = InteractableWindowsToaster(APP_NAME_HUMAN_READABLE, APP_ID)
            setting = toaster.toastNotifier.setting
        except OSError as exc:
            # The notification settings key may not exist before the first toast is shown.
            # WinRT raises Win32 ERROR_NOT_FOUND or HRESULT_FROM_WIN32(ERROR_NOT_FOUND).
            # Treat both as enabled so Windows can create the key on first delivery.
            if exc.winerror in {
                winerror.ERROR_NOT_FOUND,
                winerror.HRESULT_FROM_WIN32(winerror.ERROR_NOT_FOUND),
            }:
                setting = NotificationSetting.ENABLED
            else:
                _warn_failed_get_setting()
                setting = NotificationSetting.DISABLED_BY_MANIFEST

        except Exception:
            _warn_failed_get_setting()
            setting = NotificationSetting.DISABLED_BY_MANIFEST

        return setting

    @functools.cache
    def _ensure_aumid() -> None:
        key_path = f"SOFTWARE\\Classes\\AppUserModelId\\{APP_ID}"
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_path) as master_key:
            winreg.SetValueEx(master_key, "DisplayName", 0, winreg.REG_SZ, APP_NAME_HUMAN_READABLE)
            winreg.SetValueEx(master_key, "IconUri", 0, winreg.REG_SZ, str(assets.ICON))

    def _is_disabled() -> bool:
        """Return ``True`` if notifications are disabled."""
        try:
            _ensure_aumid()
        except Exception:
            logger.opt(exception=True).warning("Failed to register AUMID for toast notifications")
            return True

        return GlobalConfig.load().disable_notifications or _get_notification_setting() != NotificationSetting.ENABLED

    # ── Public API ─────────────────────────────────────────────────────────────────

    def notify(
        title: str,
        body: str = "",
        *,
        duration: ToastDuration = ToastDuration.Default,
    ) -> None:
        """Fire-and-forget toast notification.

        Non-blocking; returns immediately.  Does nothing on non-Windows or when
        windows_toasts is unavailable.
        """
        if _is_disabled():
            return

        try:
            InteractableWindowsToaster(APP_NAME_HUMAN_READABLE, APP_ID).show_toast(_build_toast(title, body, duration))
        except Exception:
            logger.opt(exception=True).warning("Failed to show toast notification")

    def notify_with_button(
        title: str,
        body: str = "",
        *,
        button: str = "OK",
        duration: ToastDuration = ToastDuration.Default,
    ) -> bool:
        """Show a toast with a single action button and block until dismissed.

        Uses a ``threading.Event`` to block the calling thread until the
        Windows notification is either clicked or dismissed/timed-out.

        Returns ``True`` when the user clicked the button, ``False`` on
        timeout / dismiss / error or on non-Windows / unavailable platforms.
        """
        if _is_disabled():
            return False

        done = threading.Event()
        clicked = False

        def _on_activated(args: ToastActivatedEventArgs) -> None:
            nonlocal clicked
            clicked = args.arguments == button
            done.set()

        def _on_dismissed(_: object) -> None:  # ToastDismissedEventArgs from winrt
            done.set()

        try:
            toast = _build_toast(title, body, duration)
            toast.on_activated = _on_activated
            toast.on_dismissed = _on_dismissed
            toast.AddAction(ToastButton(content=button, arguments=button))
            InteractableWindowsToaster(APP_NAME_HUMAN_READABLE, APP_ID).show_toast(toast)
            done.wait()  # block until on_activated or on_dismissed fires
        except Exception:
            logger.opt(exception=True).warning("Failed to show toast notification")
            return False

        return clicked

else:

    def notify(title: str, body: str = "", *, duration: Duration = Duration.Default) -> None:  # noqa: ARG001
        """No-op on non-Windows platforms or when notification dependencies are unavailable."""
        return

    def notify_with_button(
        title: str,  # noqa: ARG001
        body: str = "",  # noqa: ARG001
        *,
        button: str = "OK",  # noqa: ARG001
        duration: Duration = Duration.Default,  # noqa: ARG001
    ) -> bool:
        """No-op on non-Windows platforms or when notification dependencies are unavailable."""
        return False


__all__ = ["Duration", "notify", "notify_with_button"]
