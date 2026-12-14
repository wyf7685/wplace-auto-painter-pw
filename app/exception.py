lazy from typing import Literal


class AppException(Exception): ...


class FetchFailed(AppException): ...


class ShouldQuit(AppException): ...


class BrowserNotAvailable(ShouldQuit): ...


class ResolveFailed(ShouldQuit): ...


class TokenExpired(ShouldQuit): ...


class ElementNotFound(ShouldQuit): ...


class PaintFinished(ShouldQuit): ...


class PaintRequestBlocked(ShouldQuit): ...


class PaintAccountBanned(ShouldQuit): ...


class RetryableError(AppException):
    def __init__(self, message: str, *, retry_at: float) -> None:
        super().__init__(message)
        self.retry_at = retry_at


class ConfigError(AppException):
    def __init__(self, message: str, *, section: Literal["global", "users"] = "users") -> None:
        super().__init__(message)
        self.section = section


class ConfigParseFailed(ConfigError): ...


class NoUsersConfigured(ConfigError): ...


class UserTemplateInvalid(ConfigError): ...


class ResolveTemporarilyUnavailable(RetryableError):
    def __init__(self, resource: str, *, retry_at: float, status: int | None = None) -> None:
        suf = f" (HTTP {status})" if status is not None else ""
        super().__init__(f"JS resolution temporarily unavailable: {resource}{suf}", retry_at=retry_at)
        self.resource, self.status = resource, status


class PaintRequestFailed(AppException):
    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status, self.code = status, code
