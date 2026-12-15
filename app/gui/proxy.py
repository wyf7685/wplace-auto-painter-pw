from urllib.parse import urlsplit
lazy from urllib.request import getproxies, proxy_bypass

from PySide6.QtNetwork import QNetworkProxy

from app.proxy import parse_proxy


def network_proxy(url: str, proxy: str | None) -> QNetworkProxy:
    """Resolve one request without consulting or changing Qt's application proxy."""
    if proxy is None:
        target = urlsplit(url)
        proxies = getproxies()
        proxy = proxies.get(target.scheme) or proxies.get("all")
        if not proxy or proxy_bypass(target.netloc):
            return QNetworkProxy(QNetworkProxy.ProxyType.NoProxy)

    endpoint = parse_proxy(proxy)
    kind = QNetworkProxy.ProxyType.HttpProxy if endpoint.scheme == "http" else QNetworkProxy.ProxyType.Socks5Proxy
    return QNetworkProxy(
        kind,
        endpoint.hostname,
        endpoint.effective_port,
        endpoint.username or "",
        endpoint.password or "",
    )
