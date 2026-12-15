from urllib.parse import unquote, urlsplit
lazy from urllib.request import getproxies_environment, proxy_bypass

from PySide6.QtNetwork import QNetworkProxy

from app.config import DEFAULT_PROXY_PORTS, parse_proxy


def network_proxy(url: str, proxy: str | None) -> QNetworkProxy:
    """Resolve one request without consulting or changing Qt's application proxy."""
    if proxy is None:
        target = urlsplit(url)
        proxies = getproxies_environment()
        proxy = proxies.get(target.scheme) or proxies.get("all")
        if not proxy or proxy_bypass(target.netloc):
            return QNetworkProxy(QNetworkProxy.ProxyType.NoProxy)

    endpoint = parse_proxy(proxy)
    assert endpoint.hostname is not None
    kind = QNetworkProxy.ProxyType.HttpProxy if endpoint.scheme == "http" else QNetworkProxy.ProxyType.Socks5Proxy
    return QNetworkProxy(
        kind,
        endpoint.hostname,
        endpoint.port or DEFAULT_PROXY_PORTS[endpoint.scheme],
        unquote(endpoint.username or ""),
        unquote(endpoint.password or ""),
    )
