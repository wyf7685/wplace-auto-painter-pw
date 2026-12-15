from dataclasses import dataclass, field
lazy from typing import Literal
lazy from urllib.parse import unquote, urlsplit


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
    if any(ord(ch) < 0x20 or ch.isspace() for ch in value):
        raise ValueError("invalid proxy URL")
    try:
        parsed = urlsplit(proxy_url(value) or "")
        port = parsed.port
    except ValueError:
        raise ValueError("invalid proxy URL") from None
    scheme = parsed.scheme
    hostname = parsed.hostname
    if (
        scheme not in ("http", "socks5")
        or not hostname
        or port == 0
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("invalid proxy URL")
    return ProxyEndpoint(
        scheme,
        hostname,
        port,
        unquote(parsed.username) if parsed.username is not None else None,
        unquote(parsed.password) if parsed.password is not None else None,
    )
