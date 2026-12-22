import pytest
from PySide6.QtNetwork import QNetworkProxy

import app.gui.update.proxy as proxy_module
from app.gui.update.proxy import network_proxy

_URL = "https://api.example.org/releases"


@pytest.fixture(autouse=True)
def clear_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.upper(), raising=False)


def test_explicit_proxy_overrides_environment_and_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://other:8888")
    monkeypatch.setenv("NO_PROXY", "*")
    proxy = network_proxy(_URL, "socks5h://a%40b:p%3Ass@[::1]:9090/")
    assert proxy.type() == QNetworkProxy.ProxyType.Socks5Proxy
    assert (proxy.hostName(), proxy.port()) == ("::1", 9090)
    assert (proxy.user(), proxy.password()) == ("a@b", "p:ss")


@pytest.mark.parametrize(
    ("raw", "kind", "port"),
    [
        ("localhost:8080", QNetworkProxy.ProxyType.HttpProxy, 8080),
        ("http://localhost", QNetworkProxy.ProxyType.HttpProxy, 80),
        ("socks://localhost", QNetworkProxy.ProxyType.Socks5Proxy, 1080),
    ],
)
def test_proxy_shorthand_and_default_ports(raw: str, kind: QNetworkProxy.ProxyType, port: int) -> None:
    proxy = network_proxy(_URL, raw)
    assert (proxy.type(), proxy.hostName(), proxy.port()) == (kind, "localhost", port)


@pytest.mark.parametrize("uppercase", [False, True])
def test_environment_proxy_precedence_and_bypass(monkeypatch: pytest.MonkeyPatch, uppercase: bool) -> None:
    def set_proxy(name: str, value: str) -> None:
        monkeypatch.setenv(name.upper() if uppercase else name, value)

    set_proxy("no_proxy", "other.org")
    assert network_proxy(_URL, None).type() == QNetworkProxy.ProxyType.NoProxy
    set_proxy("all_proxy", "socks5://fallback:1080")
    assert network_proxy(_URL, None).type() == QNetworkProxy.ProxyType.Socks5Proxy
    set_proxy("https_proxy", "http://user:pass@selected:8080")
    set_proxy("no_proxy", "other.org,example.org:8443")
    proxy = network_proxy(_URL, None)
    assert (proxy.type(), proxy.hostName(), proxy.port()) == (QNetworkProxy.ProxyType.HttpProxy, "selected", 8080)
    assert (proxy.user(), proxy.password()) == ("user", "pass")
    assert network_proxy("https://api.example.org:8443", None).type() == QNetworkProxy.ProxyType.NoProxy
    set_proxy("no_proxy", "other.org,.example.org")
    assert network_proxy(_URL, None).type() == QNetworkProxy.ProxyType.NoProxy
    assert network_proxy("https://notexample.org", None).hostName() == "selected"
    assert network_proxy("https://example.org", None).type() == QNetworkProxy.ProxyType.NoProxy
    set_proxy("no_proxy", "*.example.org")
    assert network_proxy(_URL, None).hostName() == "selected"
    set_proxy("no_proxy", "*")
    assert network_proxy(_URL, None).type() == QNetworkProxy.ProxyType.NoProxy


def test_system_proxy_and_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proxy_module, "getproxies", lambda: {"https": "http://system:3128"})
    monkeypatch.setattr(proxy_module, "proxy_bypass", lambda host: host == "example.org")
    proxy = network_proxy(_URL, None)
    assert (proxy.hostName(), proxy.port()) == ("system", 3128)
    assert network_proxy("https://example.org", None).type() == QNetworkProxy.ProxyType.NoProxy


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("raw", ["https://user:secret@host", "socks4://host", "host:99999"])
def test_invalid_proxy_never_falls_back(monkeypatch: pytest.MonkeyPatch, explicit: bool, raw: str) -> None:
    monkeypatch.setenv("all_proxy", "http://fallback:8080")
    if not explicit:
        monkeypatch.setenv("https_proxy", raw)
    with pytest.raises(ValueError, match="invalid proxy URL") as error:
        network_proxy(_URL, raw if explicit else None)
    assert "secret" not in str(error.value)
