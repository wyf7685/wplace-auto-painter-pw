import re
from dataclasses import dataclass, field
from typing import Literal
lazy from urllib.parse import unquote, urlsplit

_URL_CREDENTIALS_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s]+@")


def redact_url_credentials(text: str) -> str:
    """Strip embedded `user:pass@` credentials from URLs before logging or displaying errors."""
    return _URL_CREDENTIALS_RE.sub(r"\1***@", text)


class ProxyError(ValueError):
    def __init__(self, code: Literal["https", "scheme", "host", "port", "components", "characters", "format"]) -> None:
        super().__init__(f"invalid proxy URL: {code}")
        self.code = code


@dataclass(frozen=True, slots=True)
class ProxyEndpoint:
    scheme: Literal["http", "socks5"]
    hostname: str
    port: int | None
    username: str | None = field(repr=False)
    password: str | None = field(repr=False)

    @property
    def effective_port(self) -> int:
        return self.port or (80 if self.scheme == "http" else 1080)


def proxy_url(value: str | None) -> str | None:
    """Normalize browser shorthand without rewriting the user's saved proxy setting."""
    if not value:
        return None
    if "://" not in value:
        return f"http://{value}"
    scheme, address = value.split("://", 1)
    if scheme.lower() in {"socks", "socks5h"}:
        return f"socks5://{address}"
    return value


def parse_proxy(value: str) -> ProxyEndpoint:
    """Validate the endpoint without including credentials in errors."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in value):
        raise ProxyError("characters")
    try:
        parsed = urlsplit(proxy_url(value) or "")
    except ValueError:
        raise ProxyError("format") from None
    scheme = parsed.scheme
    if scheme not in ("http", "socks5"):
        raise ProxyError("https" if scheme == "https" else "scheme")
    hostname = parsed.hostname
    if not hostname:
        raise ProxyError("host")
    try:
        port = parsed.port
    except ValueError:
        raise ProxyError("port") from None
    if port == 0:
        raise ProxyError("port")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ProxyError("components")
    return ProxyEndpoint(
        scheme,
        hostname,
        port,
        unquote(parsed.username) if parsed.username is not None else None,
        unquote(parsed.password) if parsed.password is not None else None,
    )
