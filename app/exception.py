from collections.abc import Generator
from typing import TYPE_CHECKING, Literal, cast, overload


@overload
def flatten_exception_group[T: BaseException](exc: BaseExceptionGroup[T]) -> Generator[T]: ...
@overload
def flatten_exception_group[T: BaseException](exc: BaseExceptionGroup[T] | T) -> Generator[T]: ...


def flatten_exception_group[T: BaseException](
    exc: BaseExceptionGroup[T] | T,
) -> Generator[T]:
    if not isinstance(exc, BaseExceptionGroup):
        yield exc
        return

    if TYPE_CHECKING:
        exc = cast("BaseExceptionGroup[T]", exc)
    for child in exc.exceptions:
        yield from flatten_exception_group(child)


class AppException(Exception):
    """Base class for application-specific exceptions."""


class RetryableError(AppException):
    """A recoverable error with a monotonic deadline for the next attempt."""

    def __init__(self, message: str, *, retry_at: float) -> None:
        super().__init__(message)
        self.retry_at = retry_at


class ConfigError(AppException):
    """Exception raised for errors in the configuration."""

    def __init__(self, message: str, *, section: Literal["global", "users"]) -> None:
        super().__init__(message)
        self.section = section


class ConfigParseFailed(ConfigError):
    """Exception raised when parsing the configuration fails."""


class UserConfigError(ConfigError):
    """Exception raised for errors in user configuration."""

    def __init__(self, message: str) -> None:
        super().__init__(message, section="users")


class NoUsersConfigured(UserConfigError):
    """Exception raised when no users are configured."""


class UserTemplateInvalid(UserConfigError):
    """Exception raised when a user's template configuration is invalid."""


class FetchFailed(AppException):
    """Exception raised when fetching data fails."""


class ShouldQuit(AppException):
    """Exception to signal that a loop should stop."""


class BrowserNotAvailable(ShouldQuit):
    """Exception raised when the configured Playwright browser is not available."""


class ResolveFailed(ShouldQuit):
    """Exception raised when resolving JS functions fails."""


class ResolveTemporarilyUnavailable(RetryableError):
    """A shared resolver dependency is unavailable until a monotonic deadline."""

    def __init__(self, resource: str, *, retry_at: float, status: int | None = None) -> None:
        suffix = f" (HTTP {status})" if status is not None else ""
        super().__init__(f"JS resolution temporarily unavailable: {resource}{suffix}", retry_at=retry_at)
        self.resource = resource
        self.status = status


class TokenExpired(ShouldQuit):
    """Exception raised when an authentication token has expired."""


class ElementNotFound(ShouldQuit):
    """Exception raised when a required page element is not found."""


class PaintFinished(ShouldQuit):
    """Exception raised when painting is finished."""


class PaintRequestFailed(AppException):
    """Exception raised when a paint request is rejected but may be retried."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class PaintRequestBlocked(ShouldQuit):
    """Exception raised when paint requests are blocked by a network or integrity policy."""


class PaintAccountBanned(ShouldQuit):
    """Exception raised when a paint timeout response indicates that the account is banned."""
