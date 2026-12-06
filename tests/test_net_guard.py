"""Tests for pipeline/net_guard.py, and the `public_only` fetch that uses it.

No test here reaches the network: names resolve through a monkeypatched
`getaddrinfo`, IP literals through the real one restricted to numeric hosts,
and every server is a local one on 127.0.0.1 — which is exactly the kind of
address the guard exists to refuse, so each test that needs to reach one
switches off the one check it is not about.
"""

import socket
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from pipeline import net_guard
from pipeline import screen as screen_mod
from pipeline.net_guard import BlockedURL, check_url, is_public_address

ROOT = Path(__file__).resolve().parent.parent
APPLY_PAGE = "<html><body><h1>Analyst</h1>" + "x" * 400 + "<button>Apply now</button></body></html>"


def test_importable_without_requests_or_urllib3():
    """The UI imports pipeline.screen, which imports this module, and a hosted
    board's runtime may not carry requests. A fresh interpreter, because this
    one already has both loaded — blocking them here would not catch a
    top-level import added to either module. check_url needs only the
    standard library, so a refusal by shape still works without them."""
    probe = (
        "import sys; sys.modules['requests'] = None; sys.modules['urllib3'] = None; "
        "import pipeline.net_guard as g; import pipeline.screen; "
        "assert not g.is_public_address('127.0.0.1'); "
        "\ntry:\n    g.check_url('ftp://jobs.example/')\n"
        "except g.BlockedURL as e:\n    assert e.reason == g.R_SCHEME\n"
        "else:\n    raise SystemExit('check_url let an ftp link through')\n"
    )
    res = subprocess.run([sys.executable, "-c", probe], cwd=ROOT,
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


# ── helpers ─────────────────────────────────────────────────────────────────

def _addrinfo(ip: str, port: int):
    if ":" in ip:
        return (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0))
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))


@pytest.fixture
def resolver(monkeypatch):
    """Point getaddrinfo at a table: `resolver({"jobs.example": ["8.8.8.8"]})`.
    A name not in the table fails as an unknown name does. Every call is
    recorded, so a test can see the host and port that were asked about."""
    calls = []

    def install(table):
        def fake(host, port, *args, **kwargs):
            calls.append((host, port))
            if host not in table:
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
            return [_addrinfo(ip, port) for ip in table[host]]
        monkeypatch.setattr(net_guard.socket, "getaddrinfo", fake)
        return calls

    return install


@pytest.fixture
def numeric_only(monkeypatch):
    """The real resolver, refusing anything that is not an IP literal — so the
    literal spellings (`127.1`, `2130706433`) are parsed the way the C library
    parses them, without a DNS query."""
    real = socket.getaddrinfo

    def numeric(host, port, *args, **kwargs):
        kwargs["flags"] = kwargs.get("flags", 0) | socket.AI_NUMERICHOST
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(net_guard.socket, "getaddrinfo", numeric)


@contextmanager
def http_server(routes):
    """A real HTTP server on 127.0.0.1. `routes` maps a path to
    (status, headers, body); any other path is a 404. Yields (base, hits),
    `hits` being every path requested, in order."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            status, headers, body = routes.get(self.path, (404, {}, "not found"))
            payload = body.encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def raw_listener():
    """A bare TCP listener on 127.0.0.1 that is never accepted from until the
    test asks, so a test can see whether a connection was made at all, and
    whether anything was sent on it."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    try:
        yield sock, sock.getsockname()[1]
    finally:
        sock.close()


def _closed_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _allow_port(monkeypatch, port):
    monkeypatch.setattr(net_guard, "_ALLOWED_PORTS", frozenset({80, 443, port}))


# ── is_public_address ───────────────────────────────────────────────────────

class TestIsPublicAddress:
    @pytest.mark.parametrize("ip", [
        "8.8.8.8",
        "1.1.1.1",
        "2001:4860:4860::8888",
        "::ffff:8.8.8.8",       # mapped: judged as the IPv4 address it reaches
        "64:ff9b::808:808",     # NAT64 of a public address
    ])
    def test_public(self, ip):
        assert is_public_address(ip) is True

    @pytest.mark.parametrize("ip", [
        # RFC 1918
        "10.0.0.1", "172.16.5.4", "172.31.255.254", "192.168.1.10",
        # loopback, unspecified
        "127.0.0.1", "127.255.255.254", "0.0.0.0", "::1", "::",
        # link-local, including the cloud metadata address
        "169.254.169.254", "fe80::1", "fe80::1%eth0",
        # the tailnet's shared address space, MagicDNS included
        "100.64.0.1", "100.100.100.100", "100.127.255.254",
        # unique-local, including a tailnet's IPv6 range
        "fc00::1", "fd7a:115c:a1e0::1",
        # IPv4-mapped forms of private addresses
        "::ffff:127.0.0.1", "::ffff:192.168.1.1", "::ffff:100.64.0.1",
        # multicast is_global does not exclude
        "224.0.0.1", "239.255.255.250", "ff02::1", "ff0e::1",
        # addresses that carry a private IPv4 address inside them
        "64:ff9b::c0a8:101", "64:ff9b::7f00:1", "::7f00:1",
        "255.255.255.255",
    ])
    def test_not_public(self, ip):
        assert is_public_address(ip) is False

    @pytest.mark.parametrize("junk", ["", "localhost", "not an ip", "999.1.1.1", None, "8.8.8.8:80"])
    def test_unparseable_is_not_public(self, junk):
        assert is_public_address(junk) is False


# ── check_url ───────────────────────────────────────────────────────────────

class TestCheckUrlRefusesTheShape:
    """Refusals decided by the URL alone, before anything is resolved."""

    @pytest.fixture(autouse=True)
    def _no_resolution(self, monkeypatch):
        def fail(*args, **kwargs):
            raise AssertionError("a refusal by shape must not resolve the host")
        monkeypatch.setattr(net_guard.socket, "getaddrinfo", fail)

    @pytest.mark.parametrize("url", [
        "ftp://jobs.example/posting",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "gopher://jobs.example/",
        "jobs.example/posting",
        "",
    ])
    def test_scheme(self, url):
        with pytest.raises(BlockedURL) as exc:
            check_url(url)
        assert exc.value.reason == net_guard.R_SCHEME

    @pytest.mark.parametrize("url", [
        "http://user:secret@jobs.example/",
        "https://user@jobs.example/",
        "http://@jobs.example/",
        "http://jobs.example@127.0.0.1/",
    ])
    def test_userinfo(self, url):
        with pytest.raises(BlockedURL) as exc:
            check_url(url)
        assert exc.value.reason == net_guard.R_USERINFO

    @pytest.mark.parametrize("url", [
        "http://jobs.example:8080/",
        "https://jobs.example:8443/",
        "http://jobs.example:22/",
        "http://jobs.example:abc/",
        "http://jobs.example:99999/",
    ])
    def test_port(self, url):
        with pytest.raises(BlockedURL) as exc:
            check_url(url)
        assert exc.value.reason == net_guard.R_PORT

    @pytest.mark.parametrize("url", ["http:///jobs", "https://", "http://[::1/"])
    def test_no_host(self, url):
        with pytest.raises(BlockedURL) as exc:
            check_url(url)
        assert exc.value.reason == net_guard.R_MALFORMED

    def test_reason_is_the_message(self):
        with pytest.raises(BlockedURL) as exc:
            check_url("ftp://jobs.example/")
        assert str(exc.value) == exc.value.reason
        assert isinstance(exc.value, ValueError)


class TestCheckUrlResolves:
    def test_public_host_passes(self, resolver):
        calls = resolver({"jobs.example": ["8.8.8.8", "2001:4860:4860::8888"]})
        check_url("https://jobs.example/view/1")
        assert calls == [("jobs.example", 443)]

    @pytest.mark.parametrize("url,port", [
        ("http://jobs.example/", 80),
        ("http://jobs.example:80/", 80),
        ("https://jobs.example:443/", 443),
        ("HTTPS://Jobs.Example/", 443),
    ])
    def test_allowed_ports_and_default(self, resolver, url, port):
        calls = resolver({"jobs.example": ["8.8.8.8"]})
        check_url(url)
        assert calls == [("jobs.example", port)]

    def test_one_private_address_among_public_ones_is_refused(self, resolver):
        # The connection may use any address the name resolves to, so one
        # private answer is enough to refuse.
        resolver({"jobs.example": ["8.8.8.8", "192.168.1.20"]})
        with pytest.raises(BlockedURL) as exc:
            check_url("https://jobs.example/")
        assert exc.value.reason == net_guard.R_INTERNAL

    @pytest.mark.parametrize("ip", ["127.0.0.1", "100.64.3.4", "fd00::5", "::ffff:10.0.0.1"])
    def test_name_resolving_inside_is_refused(self, resolver, ip):
        resolver({"vault.example": [ip]})
        with pytest.raises(BlockedURL) as exc:
            check_url("https://vault.example/")
        assert exc.value.reason == net_guard.R_INTERNAL

    def test_unknown_name(self, resolver):
        resolver({})
        with pytest.raises(BlockedURL) as exc:
            check_url("https://nowhere.example/")
        assert exc.value.reason == net_guard.R_NOT_FOUND

    def test_a_resolver_outage_does_not_blame_the_link(self, monkeypatch):
        def outage(*args, **kwargs):
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        monkeypatch.setattr(net_guard.socket, "getaddrinfo", outage)
        with pytest.raises(BlockedURL) as exc:
            check_url("https://jobs.example/")
        assert exc.value.reason == net_guard.R_LOOKUP_DOWN

    def test_empty_answer(self, resolver):
        resolver({"jobs.example": []})
        with pytest.raises(BlockedURL) as exc:
            check_url("https://jobs.example/")
        assert exc.value.reason == net_guard.R_NOT_FOUND

    def test_unencodable_name(self, monkeypatch):
        def fail(*args, **kwargs):
            raise UnicodeError("label too long")
        monkeypatch.setattr(net_guard.socket, "getaddrinfo", fail)
        with pytest.raises(BlockedURL) as exc:
            check_url("https://" + "a" * 80 + ".example/")
        assert exc.value.reason == net_guard.R_NOT_FOUND

    @pytest.mark.parametrize("url", [
        "http://127.0.0.1/",
        "http://127.1/",
        "http://2130706433/",
        "http://0x7f000001/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.100/",
        "http://192.168.1.1/",
        "http://0.0.0.0/",
    ])
    def test_ip_literals_go_through_the_same_check(self, numeric_only, url):
        # Whether `127.1` or `0x7f000001` is an address at all is the platform
        # resolver's call (glibc and macOS read them; Windows may not). Either
        # it reads the spelling as the internal address and the guard refuses
        # that, or it reads nothing, which is nothing a connection could reach.
        from urllib.parse import urlsplit
        try:
            socket.getaddrinfo(urlsplit(url).hostname, 80, flags=socket.AI_NUMERICHOST)
            expected = net_guard.R_INTERNAL
        except socket.gaierror:
            # Not on the server's own platform, where every spelling here is
            # an address: there the case must exercise the address check.
            assert not sys.platform.startswith("linux"), url
            expected = net_guard.R_NOT_FOUND
        with pytest.raises(BlockedURL) as exc:
            check_url(url)
        assert exc.value.reason == expected

    def test_public_ip_literal_passes(self, numeric_only):
        check_url("https://8.8.8.8/")


# ── guarded_session ─────────────────────────────────────────────────────────

class TestGuardedSession:
    def test_ignores_environment_proxies(self, monkeypatch):
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:3128")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:3128")
        session = net_guard.guarded_session()
        assert session.trust_env is False
        settings = session.merge_environment_settings(
            "https://jobs.example/", {}, None, None, None)
        assert not settings["proxies"]

    def test_both_schemes_are_guarded(self):
        session = net_guard.guarded_session()
        guarded = net_guard._guarded_adapter_class()
        assert isinstance(session.get_adapter("http://jobs.example/"), guarded)
        assert isinstance(session.get_adapter("https://jobs.example/"), guarded)

    def test_an_explicit_proxy_is_refused(self):
        session = net_guard.guarded_session()
        with pytest.raises(BlockedURL) as exc:
            session.get("http://jobs.example/", proxies={"http": "http://127.0.0.1:3128"}, timeout=3)
        assert exc.value.reason == net_guard.R_PROXY

    def test_refused_at_connect_even_without_check_url(self, monkeypatch):
        """The rebinding case: check_url saw a public address, the second
        lookup answered loopback. The session judges the address the socket
        reached, and BlockedURL reaches the caller unwrapped."""
        monkeypatch.setattr(net_guard, "check_url", lambda url: None)
        with http_server({"/": (200, {}, "secret")}) as (base, hits):
            _allow_port(monkeypatch, int(base.rsplit(":", 1)[1]))
            with pytest.raises(BlockedURL) as exc:
                net_guard.guarded_session().get(base + "/", timeout=3)
            assert exc.value.reason == net_guard.R_INTERNAL
            assert hits == []

    @pytest.mark.parametrize("scheme", ["http", "https"])
    def test_closed_before_a_byte_is_sent(self, monkeypatch, scheme):
        # For https that means before the TLS ClientHello, which would itself
        # tell the service behind the address something.
        with raw_listener() as (listener, port):
            _allow_port(monkeypatch, port)
            with pytest.raises(BlockedURL):
                net_guard.guarded_session().get(f"{scheme}://127.0.0.1:{port}/", timeout=3)
            listener.settimeout(3)
            conn, _ = listener.accept()   # the TCP connect did happen...
            with conn:
                conn.settimeout(3)
                assert conn.recv(1024) == b""   # ...and nothing was sent on it

    def test_an_unlisted_port_is_refused_before_connecting(self):
        # A forwarded port on the household's own public address would pass
        # the address check, so the port is checked too — before the connect.
        with raw_listener() as (listener, port):
            with pytest.raises(BlockedURL) as exc:
                net_guard.guarded_session().get(f"http://127.0.0.1:{port}/", timeout=3)
            assert exc.value.reason == net_guard.R_PORT
            listener.setblocking(False)
            with pytest.raises(BlockingIOError):
                listener.accept()

    def test_a_public_peer_is_allowed(self, monkeypatch):
        # The other half of the switch: with the peer judged public, the same
        # session reads the page normally.
        monkeypatch.setattr(net_guard, "is_public_address", lambda ip: True)
        with http_server({"/": (200, {}, "hello")}) as (base, hits):
            _allow_port(monkeypatch, int(base.rsplit(":", 1)[1]))
            resp = net_guard.guarded_session().get(base + "/", timeout=3)
        assert resp.text == "hello"
        assert hits == ["/"]


# ── fetch_and_classify(public_only=True) ────────────────────────────────────

class TestFetchPublicOnly:
    def _port(self, base):
        return int(base.rsplit(":", 1)[1])

    def test_refuses_a_redirect_to_a_private_address(self, monkeypatch):
        """The first hop is let through (it is a local test server); the
        Location must then meet the real check, and the private target must
        never be requested."""
        real_check = net_guard.check_url
        checked = []

        def first_hop_allowed(url):
            checked.append(url)
            if len(checked) > 1:
                real_check(url)

        monkeypatch.setattr(net_guard, "check_url", first_hop_allowed)
        monkeypatch.setattr(net_guard, "_check_peer", lambda sock: None)
        monkeypatch.setattr(net_guard.socket, "getaddrinfo",
                            lambda host, port, *a, **k: [_addrinfo("127.0.0.1", port)])
        routes = {"/job": (302, {"Location": "http://vault.home.example/admin"}, "")}
        with http_server(routes) as (base, hits):
            _allow_port(monkeypatch, self._port(base))
            with pytest.raises(BlockedURL) as exc:
                screen_mod.fetch_and_classify(base + "/job", timeout=3, public_only=True)
        assert exc.value.reason == net_guard.R_INTERNAL
        assert checked == [base + "/job", "http://vault.home.example/admin"]
        assert hits == ["/job"]

    def test_a_relative_location_is_checked_as_the_absolute_url(self, monkeypatch):
        checked = []

        def record_then_refuse(url):
            checked.append(url)
            if len(checked) > 1:
                raise BlockedURL(net_guard.R_INTERNAL)

        monkeypatch.setattr(net_guard, "check_url", record_then_refuse)
        monkeypatch.setattr(net_guard, "_check_peer", lambda sock: None)
        routes = {"/a/job": (301, {"Location": "../secret"}, "")}
        with http_server(routes) as (base, hits):
            _allow_port(monkeypatch, self._port(base))
            with pytest.raises(BlockedURL):
                screen_mod.fetch_and_classify(base + "/a/job", timeout=3, public_only=True)
        assert checked == [base + "/a/job", base + "/secret"]
        assert hits == ["/a/job"]

    def test_rebinding_is_refused_at_connect(self, monkeypatch):
        # check_url waved it through; the connection still reached loopback.
        monkeypatch.setattr(net_guard, "check_url", lambda url: None)
        with http_server({"/job": (200, {}, APPLY_PAGE)}) as (base, hits):
            _allow_port(monkeypatch, self._port(base))
            with pytest.raises(BlockedURL) as exc:
                screen_mod.fetch_and_classify(base + "/job", timeout=3, public_only=True)
        assert exc.value.reason == net_guard.R_INTERNAL
        assert hits == []

    def test_refused_first_url_never_connects(self, numeric_only, monkeypatch):
        monkeypatch.setattr(net_guard, "guarded_session", _session_that_must_not_send)
        with pytest.raises(BlockedURL) as exc:
            screen_mod.fetch_and_classify("http://127.0.0.1/job", public_only=True)
        assert exc.value.reason == net_guard.R_INTERNAL
        with pytest.raises(BlockedURL) as exc:
            screen_mod.fetch_and_classify("ftp://jobs.example/job", public_only=True)
        assert exc.value.reason == net_guard.R_SCHEME

    def test_a_readable_page_keeps_the_usual_shape(self, monkeypatch):
        monkeypatch.setattr(net_guard, "check_url", lambda url: None)
        monkeypatch.setattr(net_guard, "_check_peer", lambda sock: None)
        routes = {
            "/old": (302, {"Location": "/job"}, ""),
            "/job": (200, {}, APPLY_PAGE),
        }
        with http_server(routes) as (base, hits):
            _allow_port(monkeypatch, self._port(base))
            got = screen_mod.fetch_and_classify(base + "/old", timeout=3, public_only=True)
        assert got == ("active", "apply control visible", APPLY_PAGE)
        assert hits == ["/old", "/job"]

    def test_too_many_redirects_matches_the_unguarded_path(self, monkeypatch):
        monkeypatch.setattr(net_guard, "check_url", lambda url: None)
        monkeypatch.setattr(net_guard, "_check_peer", lambda sock: None)
        with http_server({"/loop": (302, {"Location": "/loop"}, "")}) as (base, hits):
            _allow_port(monkeypatch, self._port(base))
            guarded = screen_mod.fetch_and_classify(base + "/loop", timeout=3, public_only=True)
            guarded_hits = len(hits)
            hits.clear()
            unguarded = screen_mod.fetch_and_classify(base + "/loop", timeout=3)
            unguarded_hits = len(hits)
        assert guarded == unguarded == ("uncertain", "request error: Exceeded 5 redirects.", "")
        assert guarded_hits == unguarded_hits == screen_mod._MAX_REDIRECTS + 1

    def test_a_request_error_is_still_uncertain(self, monkeypatch):
        monkeypatch.setattr(net_guard, "check_url", lambda url: None)
        port = _closed_port()
        _allow_port(monkeypatch, port)
        result, reason, body = screen_mod.fetch_and_classify(
            f"http://127.0.0.1:{port}/job", timeout=3, public_only=True)
        assert (result, body) == ("uncertain", "")
        assert reason.startswith("request error: ")

    def test_a_wrapped_refusal_is_unwrapped(self, monkeypatch):
        # Today BlockedURL reaches the caller as itself; if a urllib3 or
        # requests release starts wrapping connect errors, the caller must
        # still get the sentence, not an "uncertain".
        class WrappingSession:
            def get(self, url, **kwargs):
                try:
                    raise BlockedURL(net_guard.R_INTERNAL)
                except BlockedURL as inner:
                    raise requests.ConnectionError(inner)

            def close(self):
                pass

        monkeypatch.setattr(net_guard, "check_url", lambda url: None)
        monkeypatch.setattr(net_guard, "guarded_session", WrappingSession)
        with pytest.raises(BlockedURL) as exc:
            screen_mod.fetch_and_classify("https://jobs.example/job", public_only=True)
        assert exc.value.reason == net_guard.R_INTERNAL


class TestFetchUnguardedUnchanged:
    """Without `public_only` the fetch is exactly what it was: the pipeline
    and the local UI read whatever the URL names, loopback included."""

    def test_reaches_a_local_server_without_the_guard(self, monkeypatch):
        def boom(*args, **kwargs):
            raise AssertionError("the unguarded fetch must not consult net_guard")
        monkeypatch.setattr(net_guard, "check_url", boom)
        monkeypatch.setattr(net_guard, "guarded_session", boom)
        routes = {
            "/old": (302, {"Location": "/job"}, ""),
            "/job": (200, {}, APPLY_PAGE),
        }
        with http_server(routes) as (base, hits):
            got = screen_mod.fetch_and_classify(base + "/old", timeout=3)
        assert got == ("active", "apply control visible", APPLY_PAGE)
        assert hits == ["/old", "/job"]

    def test_a_request_error_is_uncertain(self):
        result, reason, body = screen_mod.fetch_and_classify(
            f"http://127.0.0.1:{_closed_port()}/job", timeout=3)
        assert (result, body) == ("uncertain", "")
        assert reason.startswith("request error: ")


def _session_that_must_not_send():
    class NoSend:
        def get(self, *args, **kwargs):
            raise AssertionError("a URL refused by check_url must not be requested")

        def close(self):
            pass
    return NoSend()
