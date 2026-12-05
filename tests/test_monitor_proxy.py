"""Tests for the monitor fetcher's proxy mode."""

# pyright: reportPrivateUsage=false
# ruff: file-ignore[ambiguous-unicode-character-string]

from __future__ import annotations

import base64
import http.client
from io import BytesIO
from typing import Any, ClassVar

import monitor
import pytest
from monitor import MonitorError, fetch_document, validate_public_url

_PROXY = "http://proxy.internal:3128"
_ESTABLISHED = b"HTTP/1.1 200 Connection established\r\n\r\n"


class _ProxySocket:
    def __init__(self, reply: bytes = _ESTABLISHED) -> None:
        self.reply = reply
        self.sent = b""
        self.timeouts: list[float] = []
        self.closed = False

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def makefile(self, mode: str) -> BytesIO:
        assert mode == "rb"
        return BytesIO(self.reply)

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)

    def close(self) -> None:
        self.closed = True


class _Response:
    def __init__(
        self,
        status: int,
        body: bytes = b"hello",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self._headers = headers or {"Content-Type": "text/plain"}
        self._closed = False

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self._headers.get(name, default)

    def read1(self, size: int) -> bytes:
        if not self._body:
            self._closed = True
            return b""
        chunk = self._body[:size]
        self._body = self._body[len(chunk) :]
        return chunk

    def isclosed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True


class _Connection:
    instances: ClassVar[list[_Connection]] = []
    responses: ClassVar[list[_Response]] = []

    def __init__(self, host: str, *, port: int, timeout: float) -> None:
        del timeout
        self.host = host
        self.port = port
        self.sock: Any = None
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.closed = False
        self.instances.append(self)

    def request(self, method: str, target: str, *, headers: dict[str, str]) -> None:
        self.requests.append((method, target, headers))

    def getresponse(self) -> _Response:
        return self.responses.pop(0)

    def close(self) -> None:
        self.closed = True


class _ProxyHarness:
    def __init__(self) -> None:
        self.sockets: list[_ProxySocket] = []
        self.replies: list[bytes] = []
        self.tls: list[tuple[_ProxySocket, str]] = []
        self.pinned: list[tuple[str, int]] = []
        self.resolved: list[str] = []

    @property
    def connections(self) -> list[_Connection]:
        return _Connection.instances


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> _ProxyHarness:
    state = _ProxyHarness()
    _Connection.instances = []
    _Connection.responses = []

    def connect_proxy(proxy: monitor._ProxyConfig, *, deadline: float) -> _ProxySocket:
        del deadline
        assert proxy.host == "proxy.internal"
        assert proxy.port == 3128
        sock = _ProxySocket(state.replies.pop(0) if state.replies else _ESTABLISHED)
        state.sockets.append(sock)
        return sock

    def wrap_tls(sock: _ProxySocket, host: str, deadline: float) -> _ProxySocket:
        del deadline
        state.tls.append((sock, host))
        return sock

    def connect_pinned(address: str, port: int, *, deadline: float) -> _ProxySocket:
        del deadline
        state.pinned.append((address, port))
        return _ProxySocket()

    def resolver(
        host: str, port: int, *_: object, **__: object
    ) -> list[tuple[Any, ...]]:
        state.resolved.append(host)
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(monitor, "_connect_proxy_socket", connect_proxy)
    monkeypatch.setattr(monitor, "_wrap_tls", wrap_tls)
    monkeypatch.setattr(monitor, "_connect_pinned_socket", connect_pinned)
    monkeypatch.setattr(monitor.socket, "getaddrinfo", resolver)
    monkeypatch.setattr(monitor.http.client, "HTTPConnection", _Connection)
    return state


def _set_proxies(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_https_fetch_uses_connect_tunnel_and_verified_tls(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, HTTPS_PROXY=_PROXY)
    _Connection.responses = [_Response(200, body=b"tunneled")]

    document = fetch_document(
        "https://example.com/path?q=1", timeout=5.0, max_bytes=1024
    )

    assert document.body == b"tunneled"
    assert document.source_url == "https://example.com/path?q=1"
    assert harness.resolved == []
    assert harness.pinned == []
    sent = harness.sockets[0].sent
    assert sent.startswith(b"CONNECT example.com:443 HTTP/1.1\r\n")
    assert b"Host: example.com:443\r\n" in sent
    assert b"Proxy-Authorization" not in sent
    assert sent.endswith(b"\r\n\r\n")
    assert harness.tls == [(harness.sockets[0], "example.com")]
    method, target, headers = harness.connections[0].requests[0]
    assert (method, target) == ("GET", "/path?q=1")
    assert headers["Host"] == "example.com"
    assert "Proxy-Authorization" not in headers


def test_http_fetch_uses_absolute_uri_with_proxy_credentials(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, http_proxy="http://user%40x:p%3Ass@proxy.internal:3128")
    _Connection.responses = [_Response(200)]

    fetch_document("http://example.com:8080/a?b=c", timeout=5.0, max_bytes=1024)

    assert harness.resolved == []
    assert harness.tls == []
    assert harness.sockets[0].sent == b""
    _, target, headers = harness.connections[0].requests[0]
    assert target == "http://example.com:8080/a?b=c"
    assert headers["Host"] == "example.com:8080"
    expected = base64.b64encode(b"user@x:p:ss").decode("ascii")
    assert headers["Proxy-Authorization"] == f"Basic {expected}"


def test_https_tunnel_sends_proxy_credentials_only_on_connect(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, HTTPS_PROXY="http://user:secret@proxy.internal:3128")
    _Connection.responses = [_Response(200)]

    fetch_document("https://example.com/", timeout=5.0, max_bytes=1024)

    token = base64.b64encode(b"user:secret").decode("ascii")
    assert f"Proxy-Authorization: Basic {token}\r\n".encode() in harness.sockets[0].sent
    assert "Proxy-Authorization" not in harness.connections[0].requests[0][2]


def test_proxy_scheme_selection_and_no_proxy_bypass(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, HTTPS_PROXY=_PROXY, NO_PROXY="localhost, .example.org")
    _Connection.responses = [_Response(200), _Response(200)]

    fetch_document("https://www.example.org/", timeout=5.0, max_bytes=1024)
    fetch_document("http://example.com/", timeout=5.0, max_bytes=1024)

    assert harness.sockets == []
    assert harness.resolved == ["www.example.org", "example.com"]
    assert harness.pinned == [("93.184.216.34", 443), ("93.184.216.34", 80)]


def test_redirects_through_proxy_are_revalidated_per_hop(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, HTTP_PROXY=_PROXY, HTTPS_PROXY=_PROXY)
    _Connection.responses = [
        _Response(302, headers={"Location": "https://other.example/new"}),
        _Response(200, body=b"moved"),
    ]

    document = fetch_document("http://example.com/old", timeout=5.0, max_bytes=1024)

    assert document.source_url == "https://other.example/new"
    assert document.body == b"moved"
    assert harness.sockets[0].sent == b""
    assert harness.sockets[1].sent.startswith(b"CONNECT other.example:443 ")
    assert harness.connections[0].requests[0][1] == "http://example.com/old"
    assert harness.connections[1].requests[0][1] == "/new"
    assert harness.resolved == []


@pytest.mark.parametrize(
    ("location", "message"),
    [
        ("https://other.example/?token=x", "credential-bearing"),
        ("https://user:pw@other.example/", "embedded URL credentials"),
        ("http://127.0.0.1/admin", "public IP"),
        ("ftp://other.example/", "HTTP\\(S\\) URL"),
    ],
)
def test_proxy_mode_keeps_client_side_redirect_checks(
    monkeypatch: pytest.MonkeyPatch,
    harness: _ProxyHarness,
    location: str,
    message: str,
) -> None:
    _set_proxies(monkeypatch, HTTP_PROXY=_PROXY, HTTPS_PROXY=_PROXY)
    _Connection.responses = [_Response(302, headers={"Location": location})]

    with pytest.raises(MonitorError, match=message):
        fetch_document("https://example.com/", timeout=5.0, max_bytes=1024)

    assert len(harness.sockets) == 1


def test_redirect_to_host_refused_by_proxy_is_that_targets_fetch_error(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, HTTPS_PROXY=_PROXY)
    harness.replies = [
        _ESTABLISHED,
        b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n",
    ]
    _Connection.responses = [
        _Response(301, headers={"Location": "https://blocked.example/"})
    ]

    with pytest.raises(
        monitor.EgressDeniedError, match=r"proxy refused the tunnel: HTTP 403"
    ) as caught:
        fetch_document("https://example.com/", timeout=5.0, max_bytes=1024)

    assert caught.value.status == 403
    assert caught.value.source_url == "https://blocked.example/"
    assert not isinstance(caught.value, monitor.HTTPStatusError)
    assert harness.sockets[1].sent.startswith(b"CONNECT blocked.example:443 ")
    assert harness.sockets[1].closed
    assert len(harness.connections) == 1


def test_proxy_mode_enforces_redirect_limit(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, HTTPS_PROXY=_PROXY)
    _Connection.responses = [
        _Response(302, headers={"Location": f"/hop{index}"})
        for index in range(monitor._DEFAULT_MAX_REDIRECTS + 1)
    ]

    with pytest.raises(MonitorError, match="maximum redirects exceeded"):
        fetch_document("https://example.com/", timeout=5.0, max_bytes=1024)

    assert len(harness.sockets) == monitor._DEFAULT_MAX_REDIRECTS + 1


def test_proxy_mode_enforces_size_limit(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    del harness
    _set_proxies(monkeypatch, HTTPS_PROXY=_PROXY)
    _Connection.responses = [_Response(200, body=b"x" * 32)]

    with pytest.raises(MonitorError, match="exceeds --max-bytes"):
        fetch_document("https://example.com/", timeout=5.0, max_bytes=16)


def test_proxy_mode_maps_transport_timeouts(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    del harness
    _set_proxies(monkeypatch, HTTPS_PROXY=_PROXY)

    def time_out(proxy: monitor._ProxyConfig, *, deadline: float) -> _ProxySocket:
        del proxy, deadline
        raise TimeoutError

    monkeypatch.setattr(monitor, "_connect_proxy_socket", time_out)

    with pytest.raises(MonitorError, match="fetch failed: TimeoutError"):
        fetch_document("https://example.com/", timeout=5.0, max_bytes=1024)


def test_proxy_mode_closes_socket_when_tls_fails(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, HTTPS_PROXY=_PROXY)

    def reject_tls(sock: _ProxySocket, host: str, deadline: float) -> _ProxySocket:
        del sock, host, deadline
        raise monitor.ssl.SSLCertVerificationError

    monkeypatch.setattr(monitor, "_wrap_tls", reject_tls)

    with pytest.raises(MonitorError, match="SSLCertVerificationError"):
        fetch_document("https://example.com/", timeout=5.0, max_bytes=1024)

    assert harness.sockets[0].closed


@pytest.mark.parametrize(
    "value",
    [
        "https://proxy.internal:3128",
        "socks5://proxy.internal:1080",
        "proxy.internal:3128",
    ],
)
def test_unsupported_proxy_scheme_is_rejected(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", value)

    with pytest.raises(MonitorError, match="only http:// proxies are supported"):
        fetch_document("https://example.com/", timeout=5.0, max_bytes=1024)


@pytest.mark.parametrize(
    "value",
    [
        "http://user:secret@proxy.internal:notaport",
        "http://user:secret@:3128",
        "http://user:secret@proxy.internal:0",
    ],
)
def test_invalid_proxy_url_error_never_echoes_credentials(value: str) -> None:
    with pytest.raises(MonitorError, match="configured proxy URL is invalid") as raised:
        monitor._parse_proxy_url(value)

    assert "secret" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_proxy_config_defaults_port_and_hides_credentials() -> None:
    config = monitor._parse_proxy_url(" http://user:secret@Proxy.Internal ")

    assert (config.host, config.port) == ("proxy.internal", 80)
    assert config.authorization is not None
    assert "secret" not in repr(config)
    assert "dXNlcjpzZWNyZXQ" not in repr(config)
    assert monitor._parse_proxy_url("http://proxy.internal:3128").authorization is None


@pytest.mark.parametrize(
    ("host", "no_proxy", "expected"),
    [
        ("example.com", "", False),
        ("example.com", "*", True),
        ("example.com", " , example.com ", True),
        ("Example.COM.", "example.com", True),
        ("www.example.com", ".example.com", True),
        ("badexample.com", "example.com", False),
        ("2001:db8::1", "[2001:db8::1]", True),
    ],
)
def test_no_proxy_matching(host: str, no_proxy: str, *, expected: bool) -> None:
    assert monitor._bypasses_proxy(host, no_proxy) is expected


def test_proxy_mode_validation_skips_dns_but_checks_ip_literals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", _PROXY)

    def no_dns(*args: object, **kwargs: object) -> list[tuple[Any, ...]]:
        raise AssertionError((args, kwargs))

    monkeypatch.setattr(monitor.socket, "getaddrinfo", no_dns)

    validate_public_url("https://unresolvable.example/")
    target = monitor._resolve_public_url("https://93.184.216.34/")
    assert target.addresses == ()
    assert target.proxy == monitor._ProxyConfig("proxy.internal", 3128)
    for private in ("https://10.0.0.1/", "https://[::1]/", "https://169.254.169.254/"):
        with pytest.raises(MonitorError, match="public IP"):
            validate_public_url(private)
    with pytest.raises(TimeoutError):
        monitor._resolve_public_url(
            "https://example.com/", deadline=monitor.monotonic() - 1
        )


@pytest.mark.parametrize(
    "host", ["127.1", "2130706433", "0x7f.0.0.1", "0177.0.0.1", "0xa9fea9fe"]
)
def test_proxy_mode_rejects_legacy_ipv4_literals(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", _PROXY)
    with pytest.raises(MonitorError, match="public IP"):
        validate_public_url(f"https://{host}/")


def _proxy_target(
    host: str = "example.com", port: int = 443
) -> monitor._ResolvedTarget:
    return monitor._ResolvedTarget(
        f"https://{host}/", "https", host, port, (), monitor._ProxyConfig("p", 1)
    )


@pytest.mark.parametrize(
    ("host", "authority"),
    [
        ("xn--bcher-kva.example", b"xn--bcher-kva.example:443"),
        ("2606:4700::1111", b"[2606:4700::1111]:443"),
    ],
)
def test_establish_tunnel_formats_authority(host: str, authority: bytes) -> None:
    sock = _ProxySocket(b"HTTP/1.0 200 OK\r\nProxy-Agent: test\r\n\r\n")

    monitor._establish_tunnel(
        sock,  # pyright: ignore[reportArgumentType]
        _proxy_target(host),
        monitor._ProxyConfig("p", 1),
        monitor.monotonic() + 5,
    )

    assert sock.sent.startswith(b"CONNECT " + authority + b" HTTP/1.1\r\n")
    assert len(sock.timeouts) == 2


@pytest.mark.parametrize(
    "host",
    [
        "１２７.０.０.１",
        "１２７。０。０。１",
        "１２７．０．０．１",
        "１０.０.０.１",
        "１６９.２５４.１６９.２５４",
        "０ｘ７ｆ.１",
        "127.0.0.1.",
        "0x7f.1.",
        "10.0.0.1.",
        "１２７.０.０.１。",
    ],
)
def test_proxy_mode_rejects_normalized_non_public_literals(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", _PROXY)
    with pytest.raises(MonitorError, match="public IP"):
        monitor._resolve_public_url(f"https://{host}/")


def test_proxy_mode_normalizes_host_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", _PROXY)
    for url, host in (
        ("https://９３.１８４.２１６.３４/", "93.184.216.34"),
        ("https://93.184.216.34./", "93.184.216.34"),
        ("https://bücher.example./", "xn--bcher-kva.example"),
    ):
        assert monitor._resolve_public_url(url).host == host


def test_no_proxy_uses_normalized_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", _PROXY)
    monkeypatch.setenv("NO_PROXY", "xn--bcher-kva.example")

    def resolve(*_args: object, **_kwargs: object) -> list[tuple[Any, ...]]:
        return [(2, 1, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(monitor.socket, "getaddrinfo", resolve)
    assert monitor._resolve_public_url("https://bücher.example/").proxy is None


@pytest.mark.parametrize("host", ["a" * 64 + ".example", ".", "a..b"])
def test_resolve_public_url_rejects_unencodable_host(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", _PROXY)
    with pytest.raises(MonitorError, match="cannot be encoded"):
        monitor._resolve_public_url(f"https://{host}/")


def test_establish_tunnel_propagates_malformed_proxy_reply() -> None:
    with pytest.raises(http.client.HTTPException):
        monitor._establish_tunnel(
            _ProxySocket(b"garbage\r\n\r\n"),  # pyright: ignore[reportArgumentType]
            _proxy_target(),
            monitor._ProxyConfig("p", 1),
            monitor.monotonic() + 5,
        )


class _DeadlineSocketStub:
    outcomes: ClassVar[list[BaseException | None]] = []
    created: ClassVar[list[_DeadlineSocketStub]] = []

    def __init__(self, family: int, socktype: int, proto: int) -> None:
        self.args = (family, socktype, proto)
        self.deadline = 0.0
        self.closed = False
        self.created.append(self)

    def set_deadline(self, deadline: float) -> None:
        self.deadline = deadline

    def settimeout(self, value: float) -> None:
        self.timeout = value

    def connect(self, sockaddr: tuple[Any, ...]) -> None:
        del sockaddr
        outcome = self.outcomes.pop(0)
        if outcome is not None:
            raise outcome

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def proxy_sockets(monkeypatch: pytest.MonkeyPatch) -> type[_DeadlineSocketStub]:
    _DeadlineSocketStub.created = []
    _DeadlineSocketStub.outcomes = []
    monkeypatch.setattr(monitor, "_DeadlineSocket", _DeadlineSocketStub)

    def resolver(host: str, port: int, **kwargs: int) -> list[tuple[Any, ...]]:
        assert (host, port) == ("proxy.internal", 3128)
        assert kwargs == {"type": monitor.socket.SOCK_STREAM}
        return [
            (10, 1, 6, "", ("fd00::1", port, 0, 0)),
            (2, 1, 6, "", ("10.0.0.2", port)),
        ]

    monkeypatch.setattr(monitor.socket, "getaddrinfo", resolver)
    return _DeadlineSocketStub


_PROXY_CONFIG = monitor._ProxyConfig("proxy.internal", 3128)


def test_connect_proxy_socket_tries_each_address(
    proxy_sockets: type[_DeadlineSocketStub],
) -> None:
    proxy_sockets.outcomes = [ConnectionRefusedError(), None]
    deadline = monitor.monotonic() + 5

    sock = monitor._connect_proxy_socket(_PROXY_CONFIG, deadline=deadline)

    first, second = proxy_sockets.created
    assert sock is second
    assert first.closed
    assert not second.closed
    assert second.deadline == deadline


def test_connect_proxy_socket_reports_failure_without_proxy_url(
    proxy_sockets: type[_DeadlineSocketStub],
) -> None:
    proxy_sockets.outcomes = [ConnectionRefusedError(), OSError()]

    with pytest.raises(MonitorError, match="connection to the configured proxy failed"):
        monitor._connect_proxy_socket(_PROXY_CONFIG, deadline=monitor.monotonic() + 5)

    assert all(sock.closed for sock in proxy_sockets.created)


@pytest.mark.parametrize("error", [TimeoutError(), KeyboardInterrupt()])
def test_connect_proxy_socket_reraises_timeouts_and_interrupts(
    proxy_sockets: type[_DeadlineSocketStub], error: BaseException
) -> None:
    proxy_sockets.outcomes = [error]

    with pytest.raises(type(error)):
        monitor._connect_proxy_socket(_PROXY_CONFIG, deadline=monitor.monotonic() + 5)

    assert proxy_sockets.created[0].closed
    assert len(proxy_sockets.created) == 1


def test_connect_proxy_socket_handles_resolution_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del args, kwargs
        raise monitor.socket.gaierror

    monkeypatch.setattr(monitor.socket, "getaddrinfo", fail)
    with pytest.raises(MonitorError, match="proxy hostname resolution failed"):
        monitor._connect_proxy_socket(_PROXY_CONFIG, deadline=monitor.monotonic() + 5)

    def empty(*args: object, **kwargs: object) -> list[tuple[Any, ...]]:
        del args, kwargs
        return []

    monkeypatch.setattr(monitor.socket, "getaddrinfo", empty)
    with pytest.raises(MonitorError, match="connection to the configured proxy failed"):
        monitor._connect_proxy_socket(_PROXY_CONFIG, deadline=monitor.monotonic() + 5)

    with pytest.raises(TimeoutError):
        monitor._connect_proxy_socket(_PROXY_CONFIG, deadline=monitor.monotonic() - 1)


@pytest.mark.parametrize(
    "host",
    [
        "%31%32%37.0.0.1",
        "%31%32%37%2e0%2e0%2e1",
        "example%2ecom",
        "a%",
        "﹪31﹪32﹪37.0.0.1",
        "％３１.0.0.1",
        "hooks.slack.com％2e",
    ],
)
def test_percent_escaped_hosts_are_rejected_in_proxy_and_direct_mode(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    for proxied in (True, False):
        if proxied:
            monkeypatch.setenv("HTTP_PROXY", _PROXY)
        else:
            monkeypatch.delenv("HTTP_PROXY", raising=False)
        with pytest.raises(MonitorError, match="percent escapes"):
            monitor._resolve_public_url(f"http://{host}/")


def test_percent_escaped_redirect_host_is_rejected(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, HTTP_PROXY=_PROXY)
    _Connection.responses = [
        _Response(302, headers={"Location": "http://%31%32%37.0.0.1/"})
    ]

    with pytest.raises(MonitorError, match="percent escapes"):
        fetch_document("http://example.com/", timeout=5.0, max_bytes=1024)

    assert len(harness.connections) == 1


@pytest.mark.parametrize("host", ["﹪31﹪32﹪37.0.0.1", "％３１.0.0.1"])
def test_fullwidth_percent_redirect_host_is_rejected(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness, host: str
) -> None:
    _set_proxies(monkeypatch, HTTP_PROXY=_PROXY)
    _Connection.responses = [_Response(302, headers={"Location": f"http://{host}/"})]

    with pytest.raises(MonitorError, match="percent escapes"):
        fetch_document("http://example.com/", timeout=5.0, max_bytes=1024)

    assert len(harness.connections) == 1


@pytest.mark.parametrize(
    "url",
    [
        "https://ｈｏｏｋｓ.ｓｌａｃｋ.ｃｏｍ/services/T0/B0/secret",
        "https://hooks.slack.com./services/T0/B0/secret",
        "https://ＨＯＯＫＳ.slack。com/services/T0/B0/secret",
        "https://ｄｉｓｃｏｒｄ.ｃｏｍ/api/webhooks/1/secret",
    ],
)
def test_webhook_check_runs_on_canonical_host_before_target_build(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        message = "target built for a credential-bearing webhook URL"
        raise AssertionError(message)

    monkeypatch.setattr(monitor, "_build_target", fail)
    with pytest.raises(MonitorError, match="webhook credential"):
        monitor._resolve_public_url(url)
    assert monitor.url_has_credentials(url)
    nested = "https://example.com/?next=" + url
    assert monitor.url_has_credentials(nested)
    with pytest.raises(MonitorError, match="credential"):
        monitor._resolve_public_url(nested)


def test_proxied_http_403_is_reported_as_egress_denial(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, HTTP_PROXY=_PROXY)
    _Connection.responses = [_Response(403)]

    with pytest.raises(
        monitor.EgressDeniedError, match="proxy refused the request"
    ) as caught:
        fetch_document("http://example.com/", timeout=5.0, max_bytes=1024)

    assert caught.value.source_url == "http://example.com/"
    assert not isinstance(caught.value, monitor.HTTPStatusError)
    del harness


def test_proxied_http_redirect_hop_403_is_egress_denial_of_that_hop(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, HTTP_PROXY=_PROXY)
    _Connection.responses = [
        _Response(302, headers={"Location": "http://blocked.example/"}),
        _Response(403),
    ]

    with pytest.raises(monitor.EgressDeniedError, match="proxy refused") as caught:
        fetch_document("http://example.com/", timeout=5.0, max_bytes=1024)

    assert caught.value.source_url == "http://blocked.example/"
    assert not isinstance(caught.value, monitor.HTTPStatusError)
    del harness


@pytest.mark.parametrize(
    ("scheme", "proxy"), [("https", _PROXY), ("http", ""), ("http", _PROXY)]
)
def test_other_403_responses_keep_fallback_eligible_status_error(
    monkeypatch: pytest.MonkeyPatch,
    harness: _ProxyHarness,
    scheme: str,
    proxy: str,
) -> None:
    if proxy:
        _set_proxies(monkeypatch, HTTP_PROXY=proxy, HTTPS_PROXY=proxy)
    if scheme == "http" and proxy:
        monkeypatch.setenv("NO_PROXY", "example.com")
    _Connection.responses = [_Response(403)]

    with pytest.raises(monitor.HTTPStatusError) as caught:
        fetch_document(f"{scheme}://example.com/", timeout=5.0, max_bytes=1024)

    assert caught.value.status == 403
    del harness


@pytest.mark.parametrize("deadline", [None, 5.0])
def test_direct_lookup_preserves_root_dot_but_literal_checks_use_stripped_host(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness, deadline: float | None
) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    end = None if deadline is None else monitor.monotonic() + deadline

    target = monitor._resolve_public_url("https://bücher.example./", deadline=end)
    assert harness.resolved == ["xn--bcher-kva.example."]
    assert target.host == "xn--bcher-kva.example"

    harness.resolved.clear()
    target = monitor._resolve_public_url("https://93.184.216.34./", deadline=end)
    assert target.addresses == ("93.184.216.34",)
    assert not harness.resolved
    with pytest.raises(MonitorError, match="public IP"):
        monitor._resolve_public_url("https://127.0.0.1./", deadline=end)


@pytest.mark.parametrize(
    ("host", "no_proxy", "expected"),
    [
        ("xn--bcher-kva.example", "bücher.example", True),
        ("www.xn--bcher-kva.example", ".bücher.example", True),
        ("www.xn--bcher-kva.example", "BÜCHER.example.", True),
        ("xn--bcher-kva.example", "１２３.example, ｂücher.example", True),
        ("93.184.216.34", "９３.１８４.２１６.３４", True),
        ("xn--bcher-kva.example", "bücher.other", False),
        ("example.com", "a..b, ünencodable..example", False),
    ],
)
def test_no_proxy_entries_are_idna_normalized(
    host: str, no_proxy: str, *, expected: bool
) -> None:
    assert monitor._bypasses_proxy(host, no_proxy) is expected


def test_unicode_no_proxy_entry_bypasses_proxy_for_plain_http(
    monkeypatch: pytest.MonkeyPatch, harness: _ProxyHarness
) -> None:
    _set_proxies(monkeypatch, HTTP_PROXY=_PROXY, NO_PROXY="bücher.example")

    target = monitor._resolve_public_url("http://bücher.example/path?q=1")

    assert target.proxy is None
    assert harness.resolved == ["xn--bcher-kva.example"]


@pytest.mark.parametrize(
    ("status", "denied"), [(403, True), (407, False), (502, False)]
)
def test_only_connect_403_is_an_egress_denial(
    monkeypatch: pytest.MonkeyPatch,
    harness: _ProxyHarness,
    status: int,
    denied: bool,
) -> None:
    _set_proxies(monkeypatch, HTTPS_PROXY=_PROXY)
    harness.replies = [f"HTTP/1.1 {status} No\r\nContent-Length: 0\r\n\r\n".encode()]

    with pytest.raises(
        MonitorError, match=rf"proxy refused the tunnel: HTTP {status}"
    ) as caught:
        fetch_document("https://example.com/", timeout=5.0, max_bytes=1024)

    assert isinstance(caught.value, monitor.EgressDeniedError) is denied
    if denied:
        assert isinstance(caught.value, monitor.EgressDeniedError)
        assert caught.value.source_url == "https://example.com/"
    assert harness.sockets[0].closed
