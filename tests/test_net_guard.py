"""Tests for pipeline/net_guard.py, and the `public_only` fetch that uses it.

No test here reaches the network: names resolve through a monkeypatched
`getaddrinfo`, IP literals through the real one restricted to numeric hosts,
and every server is a local one on 127.0.0.1 — which is exactly the kind of
address the guard exists to refuse, so each test that needs to reach one
switches off the one check it is not about. The exception proves the rule:
the tests about this machine's own IPv6 networks serve on one of its own
global addresses, and expect the guard to refuse it with nothing switched off
but the port rule (and, for the connect-time case, `check_url`, which stands
in for a rebinding answer).
"""

import gzip
import ipaddress
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import tracemalloc
import zlib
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
# Read before the autouse fixture below points the module elsewhere, for the
# tests that are about the machine they run on.
REAL_IF_INET6 = net_guard._IF_INET6


@pytest.fixture(autouse=True)
def _host_independent(monkeypatch, tmp_path):
    """The guard reads this machine's own IPv6 networks and the operator's
    deny list on every check. Every test starts with neither, so an address
    a test calls public is public on any machine, whatever prefix its network
    hands out; the tests about those two sources put them back."""
    monkeypatch.setattr(net_guard, "_IF_INET6", str(tmp_path / "no-if_inet6"))
    monkeypatch.delenv(net_guard.FETCH_DENY_ENV, raising=False)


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
            payload = body if isinstance(body, bytes) else body.encode()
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
def scripted_server(do_get):
    """A real HTTP server on 127.0.0.1 whose every GET is `do_get(handler,
    stop)`, for a response `http_server` cannot describe: one sent a byte at a
    time. Yields (base, stop); `stop` is set on the way out, to end a handler
    still sending."""
    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            do_get(self, stop)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", stop
    finally:
        stop.set()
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
        "::ffff:0:808:808",     # SIIT-translated public address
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
        # addresses that carry a private IPv4 address inside them, the
        # SIIT-translated block (RFC 2765) included
        "64:ff9b::c0a8:101", "64:ff9b::7f00:1", "::7f00:1", "::ffff:0:c0a8:101",
        # deprecated site-local, which is_global does not exclude
        "fec0::1", "feff::1",
        "255.255.255.255",
    ])
    def test_not_public(self, ip):
        assert is_public_address(ip) is False

    @pytest.mark.parametrize("junk", ["", "localhost", "not an ip", "999.1.1.1", None, "8.8.8.8:80"])
    def test_unparseable_is_not_public(self, junk):
        assert is_public_address(junk) is False


# ── the server's own networks, and the operator's ───────────────────────────

def _if_inet6_line(address: str, prefixlen: int, ifname: str = "eth0", flags: int = 0) -> str:
    """One line of Linux's /proc/net/if_inet6, in the kernel's own layout."""
    hexaddr = f"{int(ipaddress.IPv6Address(address)):032x}"
    return f"{hexaddr} 02 {prefixlen:02x} 00 {flags:02x} {ifname:>8}"


def _host_global_ipv6() -> list[str]:
    """The global IPv6 addresses this machine holds and could bind, read from
    the kernel independently of the module under test (tentative and
    DAD-failed addresses left out, since nothing can bind them)."""
    try:
        lines = Path(REAL_IF_INET6).read_text().splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        fields = line.split()
        if len(fields) < 6:
            continue
        address = ipaddress.IPv6Address(int(fields[0], 16))
        if address.is_global and not int(fields[4], 16) & (0x40 | 0x08):
            found.append(str(address))
    return found


class TestTheServersOwnNetworks:
    """`is_global` calls every address in the ISP's IPv6 prefix public — the
    server's own and every LAN device's — so on a dual-stack home network a
    link to either would pass. The kernel's list of the server's addresses,
    each with its prefix, is what says which of them are home."""

    @pytest.fixture
    def interfaces(self, monkeypatch, tmp_path):
        def install(*lines):
            path = tmp_path / "if_inet6"
            path.write_text("".join(line + "\n" for line in lines))
            monkeypatch.setattr(net_guard, "_IF_INET6", str(path))
        return install

    def test_the_servers_own_slaac_prefix_is_internal(self, interfaces):
        interfaces(
            _if_inet6_line("::1", 128, "lo", 0x80),
            _if_inet6_line("fe80::1a2b", 64),
            _if_inet6_line("2603:8080:7000:ceb:1a2b:3c4d:5e6f:7081", 64),
        )
        # The server itself, and a neighbour on the same /64 (a printer's web UI).
        assert is_public_address("2603:8080:7000:ceb:1a2b:3c4d:5e6f:7081") is False
        assert is_public_address("2603:8080:7000:ceb::99") is False
        # Next door in the ISP's space is somebody else's network.
        assert is_public_address("2603:8080:7000:cec::1") is True
        assert is_public_address("2001:4860:4860::8888") is True

    def test_a_dhcpv6_address_covers_only_itself(self, interfaces):
        interfaces(_if_inet6_line("2603:8080:7000:ceb::5", 128))
        assert is_public_address("2603:8080:7000:ceb::5") is False
        assert is_public_address("2603:8080:7000:ceb::6") is True

    def test_re_read_on_every_check(self, interfaces):
        # SLAAC's temporary addresses rotate, so a copy taken once goes stale.
        interfaces(_if_inet6_line("2603:8080:7000:ceb::5", 64))
        assert is_public_address("2603:8080:7000:ceb::77") is False
        interfaces(_if_inet6_line("2603:8080:7000:abc::5", 64))
        assert is_public_address("2603:8080:7000:ceb::77") is True
        assert is_public_address("2603:8080:7000:abc::77") is False

    def test_an_unreadable_line_is_skipped(self, interfaces):
        interfaces("garbage", "zz 02 40 00 00 eth0",
                   _if_inet6_line("2603:8080:7000:ceb::5", 64))
        assert is_public_address("2603:8080:7000:ceb::77") is False
        assert is_public_address("8.8.8.8") is True

    @pytest.mark.parametrize("ifname", [
        "brü".encode(),         # UTF-8, as `ip link add brü` leaves it
        b"wan\xff",             # not UTF-8 at all: the kernel takes any byte
    ])
    def test_an_interface_named_outside_ascii_costs_no_other_line(
            self, monkeypatch, tmp_path, ifname):
        """The kernel writes an interface's name into the file as raw bytes.
        Decoded as text, one such name failed the whole file, and the server's
        own /64 on an ordinary `eth9` read as public: the guard open."""
        named = _if_inet6_line("fe80::1", 64, "").rstrip().encode() + b" " + ifname
        path = tmp_path / "if_inet6"
        path.write_bytes(_if_inet6_line("2606:4700:9:9::5", 64, "eth9").encode() + b"\n"
                         + named + b"\n")
        monkeypatch.setattr(net_guard, "_IF_INET6", str(path))
        assert ipaddress.ip_network("2606:4700:9:9::/64") in net_guard._local_networks()
        assert is_public_address("2606:4700:9:9::77") is False
        assert is_public_address("2606:4700:9:9::5") is False
        assert is_public_address("2606:4700:9:a::1") is True

    def test_check_url_refuses_a_name_on_the_servers_own_prefix(self, interfaces, resolver):
        interfaces(_if_inet6_line("2603:8080:7000:ceb::5", 64))
        resolver({"printer.example": ["8.8.8.8", "2603:8080:7000:ceb::20"]})
        with pytest.raises(BlockedURL) as exc:
            check_url("http://printer.example/")
        assert exc.value.reason == net_guard.R_INTERNAL

    def test_the_connect_time_check_uses_them_too(self, interfaces):
        interfaces(_if_inet6_line("2603:8080:7000:ceb::5", 64))

        class Peer:
            closed = False

            def getpeername(self):
                return ("2603:8080:7000:ceb::20", 80, 0, 0)

            def close(self):
                self.closed = True

        sock = Peer()
        with pytest.raises(BlockedURL) as exc:
            net_guard._check_peer(sock)
        assert exc.value.reason == net_guard.R_INTERNAL
        assert sock.closed

    def test_this_machines_own_global_addresses_are_internal(self, monkeypatch):
        # Against the real kernel file rather than a fixture of its layout,
        # which would only agree with the parser it was written beside.
        addresses = _host_global_ipv6()
        if not addresses:
            pytest.skip("this machine holds no global IPv6 address")
        monkeypatch.setattr(net_guard, "_IF_INET6", REAL_IF_INET6)
        assert [a for a in addresses if is_public_address(a)] == []

    @pytest.mark.parametrize("layer", ["check_url", "connect"])
    def test_a_link_to_this_machines_own_address_is_not_read(self, monkeypatch, layer):
        """The reviewer's reproduction: a page served on the machine's own
        global IPv6 address, fetched as the hosted owner's link. Only the port
        rule is relaxed (80 and 443 need root); the address rule is real — at
        `check_url`, and with that waved through (a rebinding answer), at the
        connection."""
        monkeypatch.setattr(net_guard, "_IF_INET6", REAL_IF_INET6)
        if layer == "connect":
            monkeypatch.setattr(net_guard, "check_url", lambda url: None)
        for address in _host_global_ipv6():
            try:
                server = _Ipv6Server((address, 0, 0, 0), _OkHandler)
                break
            except OSError:
                continue
        else:
            pytest.skip("no global IPv6 address on this machine can be bound")
        _OkHandler.hits.clear()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            _allow_port(monkeypatch, port)
            with pytest.raises(BlockedURL) as exc:
                screen_mod.fetch_and_classify(f"http://[{address}]:{port}/", timeout=3,
                                              public_only=True)
            assert exc.value.reason == net_guard.R_INTERNAL
            assert _OkHandler.hits == []
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


class _Ipv6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self):
        # HTTPServer's own looks the address up in reverse DNS, which a test
        # has no business waiting on.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class _OkHandler(BaseHTTPRequestHandler):
    hits: list = []

    def do_GET(self):
        self.hits.append(self.path)
        payload = APPLY_PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class TestTheOperatorsDenyList:
    """What no interface on the server carries: the delegated prefix beyond
    the server's own /64, and the household's public IPv4 address. Every
    address listed here is public without the list, so each refusal is the
    list's doing."""

    HOME_V4 = "81.2.69.142"

    def test_listed_networks_are_internal(self, monkeypatch):
        assert is_public_address(self.HOME_V4) is True
        assert is_public_address("2603:8080:7000:abcd::1") is True
        monkeypatch.setenv(net_guard.FETCH_DENY_ENV, f"{self.HOME_V4}, 2603:8080:7000::/48")
        assert is_public_address(self.HOME_V4) is False
        assert is_public_address("2603:8080:7000:abcd::1") is False
        assert is_public_address("81.2.69.143") is True
        assert is_public_address("2603:8080:7001::1") is True
        assert is_public_address("8.8.8.8") is True

    @pytest.mark.parametrize("ip", [
        "::ffff:81.2.69.142",       # mapped
        "64:ff9b::5102:458e",       # NAT64
        "::ffff:0:5102:458e",       # SIIT-translated
    ])
    def test_a_listed_ipv4_address_inside_an_ipv6_one(self, monkeypatch, ip):
        assert is_public_address(ip) is True
        monkeypatch.setenv(net_guard.FETCH_DENY_ENV, self.HOME_V4)
        assert is_public_address(ip) is False

    @pytest.mark.parametrize("entry, inside, outside", [
        ("::ffff:81.2.69.142", ["81.2.69.142", "::ffff:81.2.69.142"], ["81.2.69.143"]),
        ("::ffff:81.2.69.0/120", ["81.2.69.200", "::ffff:81.2.69.1"], ["81.2.70.1"]),
    ])
    def test_an_entry_in_ipv4_mapped_form_is_its_ipv4_network(
            self, monkeypatch, entry, inside, outside):
        # How a dual-stack server logs an IPv4 client, so how the household's
        # address may be copied in. Kept as IPv6 it parsed, and matched nothing.
        monkeypatch.setenv(net_guard.FETCH_DENY_ENV, entry)
        assert [ip for ip in inside if is_public_address(ip)] == []
        assert all(is_public_address(ip) for ip in outside)

    def test_whitespace_and_a_host_address_with_its_prefix(self, monkeypatch):
        # An address with its prefix is how `ip addr` prints it, and is taken
        # as the network it names.
        monkeypatch.setenv(net_guard.FETCH_DENY_ENV, " 2603:8080:7000:ceb::1/56\n81.2.69.0/24 ")
        assert is_public_address("2603:8080:7000:cff::1") is False
        assert is_public_address("81.2.69.200") is False
        assert is_public_address("81.2.70.1") is True

    def test_check_url_refuses_a_listed_address(self, monkeypatch, resolver):
        monkeypatch.setenv(net_guard.FETCH_DENY_ENV, self.HOME_V4)
        resolver({"home.example": [self.HOME_V4]})
        with pytest.raises(BlockedURL) as exc:
            check_url("https://home.example/")
        assert exc.value.reason == net_guard.R_INTERNAL

    def test_a_list_with_a_typo_refuses_everything(self, monkeypatch, resolver):
        # A typo is a hole its operator believes is closed.
        monkeypatch.setenv(net_guard.FETCH_DENY_ENV, f"{self.HOME_V4}, 2603:8080:7000::/480")
        calls = resolver({"jobs.example": ["8.8.8.8"]})
        assert is_public_address("8.8.8.8") is False
        with pytest.raises(BlockedURL) as exc:
            check_url("https://jobs.example/")
        assert exc.value.reason == net_guard.R_SETTINGS
        assert calls == []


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


def _gzip_bomb(size: int) -> bytes:
    """`size` bytes of HTML-ish text, gzipped twice: a 64 MB page is under 300
    bytes on the wire, sent as `Content-Encoding: gzip, gzip`."""
    return gzip.compress(gzip.compress(b"a" * size, 9), 9)


BOMB_HEADERS = {"Content-Encoding": "gzip, gzip", "Content-Type": "text/html"}

# An empty stored deflate block, 4,096 times: valid for as long as it lasts, and
# unpacks to nothing.
EMPTY_BLOCKS = b"\x00\x00\x00\xff\xff" * 4096


def _empty_deflate(layers: int, size: int) -> bytes:
    """A zlib header and `size` bytes of empty blocks, deflated `layers - 1`
    more times — a body for `Content-Encoding: deflate` repeated `layers`
    times that decodes to nothing, which is what urllib3's deflate decoder
    buffered without limit while waiting for its first output."""
    compressors = [zlib.compressobj(9) for _ in range(layers - 1)]
    out = bytearray()

    def through(chunk, i=0, final=False):
        if i == len(compressors):
            out.extend(chunk)
            return
        data = compressors[i].compress(chunk)
        through(data + compressors[i].flush() if final else data, i + 1, final)

    through(b"\x78\x9c")
    for _ in range(size // len(EMPTY_BLOCKS)):
        through(EMPTY_BLOCKS)
    through(b"", final=True)
    return bytes(out)


def _deflate(data: bytes, *, wrapped: bool) -> bytes:
    """`data` deflated with the zlib wrapper, or as the bare stream some
    servers send under `Content-Encoding: deflate` all the same."""
    c = zlib.compressobj(6, zlib.DEFLATED, zlib.MAX_WBITS if wrapped else -zlib.MAX_WBITS)
    return c.compress(data) + c.flush()


def _peak_bytes(fn):
    """(fn(), the peak Python memory allocated while it ran, on any thread)."""
    tracemalloc.start()
    try:
        result = fn()
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def _guarded_fetch_threads():
    return [t for t in threading.enumerate() if t.name == "guarded-fetch"]


# The abort wakes a read blocked on another thread by shutting the socket down,
# which Linux guarantees; Windows does not document it for a read already
# pending. Hosted boards run on Linux, so that is where it is held to it.
linux_shutdown = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="shutdown waking a read pending on another thread is Linux's guarantee")


class TestFetchPublicIsBounded:
    """The guarded fetch runs inside the board's one evaluation slot, on a
    server other services share, so a page that is enormous, a decompression
    bomb or sent a byte at a time must neither exhaust the memory nor keep the
    slot — and with it Refresh and Push — taken. The unguarded path is left as
    it was."""

    @pytest.fixture(autouse=True)
    def _reach_local_servers(self, monkeypatch):
        monkeypatch.setattr(net_guard, "check_url", lambda url: None)
        monkeypatch.setattr(net_guard, "_check_peer", lambda sock: None)

    def _allow(self, monkeypatch, base):
        _allow_port(monkeypatch, int(base.rsplit(":", 1)[1]))

    def test_a_decompression_bomb_stops_at_the_cap(self, monkeypatch):
        cap = 1 << 20
        monkeypatch.setattr(screen_mod, "_MAX_PUBLIC_BODY_BYTES", cap)
        with http_server({"/job": (200, BOMB_HEADERS, _gzip_bomb(64 << 20))}) as (base, _):
            self._allow(monkeypatch, base)
            (result, reason, body), peak = _peak_bytes(
                lambda: screen_mod.fetch_and_classify(base + "/job", timeout=5, public_only=True))
        assert len(body) == cap, reason
        # The page unpacks to 64 MB; reading it whole, or decompressing a
        # whole socket read at once, peaks well past this. The decoders are
        # the guard's own, so this holds whatever urllib3 is installed.
        assert peak < 16 << 20

    def test_a_redirects_body_is_never_read(self, monkeypatch):
        # requests reads a redirect's whole body to fill in Response.next,
        # allow_redirects=False and stream=True notwithstanding.
        routes = {
            "/old": (302, {**BOMB_HEADERS, "Location": "/job"}, _gzip_bomb(64 << 20)),
            "/job": (200, {}, APPLY_PAGE),
        }
        with http_server(routes) as (base, hits):
            self._allow(monkeypatch, base)
            got, peak = _peak_bytes(
                lambda: screen_mod.fetch_and_classify(base + "/old", timeout=5, public_only=True))
        assert got == ("active", "apply control visible", APPLY_PAGE)
        assert hits == ["/old", "/job"]
        assert peak < 16 << 20

    def test_a_body_sent_a_byte_at_a_time_is_given_up(self, monkeypatch):
        monkeypatch.setattr(screen_mod, "_PUBLIC_FETCH_SECONDS", 1)

        def drip(handler, stop):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/html")
            handler.end_headers()
            try:
                while not stop.is_set():
                    handler.wfile.write(b"x")
                    handler.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                pass

        with scripted_server(drip) as (base, _):
            self._allow(monkeypatch, base)
            started = time.monotonic()
            got = screen_mod.fetch_and_classify(base + "/job", timeout=3, public_only=True)
            elapsed = time.monotonic() - started
        # Each byte is well inside the 3-second read timeout, which is all
        # requests' own timeout ever measures.
        assert got == ("uncertain", "request error: the page took longer than 1 seconds to load", "")
        assert elapsed < 2.5

    @linux_shutdown
    def test_headers_sent_a_byte_at_a_time_are_given_up_and_cut_off(self, monkeypatch):
        """No read loop of ours runs while http.client parses the headers, so
        only the caller's deadline answers on time, and only the abort stops
        the worker — without it the connection, and the thread, stay."""
        monkeypatch.setattr(screen_mod, "_PUBLIC_FETCH_SECONDS", 1)
        cut_off = threading.Event()

        def drip_headers(handler, stop):
            try:
                handler.wfile.write(b"HTTP/1.0 200 OK\r\nX-Slow: ")
                while not stop.is_set():
                    handler.wfile.write(b"a")
                    handler.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                cut_off.set()

        with scripted_server(drip_headers) as (base, _):
            self._allow(monkeypatch, base)
            started = time.monotonic()
            got = screen_mod.fetch_and_classify(base + "/job", timeout=3, public_only=True)
            elapsed = time.monotonic() - started
            assert got == ("uncertain",
                           "request error: the page took longer than 1 seconds to load", "")
            assert elapsed < 2.5
            assert cut_off.wait(3), "the connection outlived the deadline"
        deadline = time.monotonic() + 3
        while _guarded_fetch_threads() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _guarded_fetch_threads() == []

    def test_the_caller_is_answered_at_the_deadline_whatever_the_chain_waits_on(
            self, monkeypatch):
        # A stand-in for a wait nothing inside the chain can time: connecting
        # in turn to each of the many addresses a hostile name resolves to.
        release = threading.Event()
        aborted = []

        class Session:
            def abort(self):
                aborted.append(True)
                release.set()

            def close(self):
                pass

        monkeypatch.setattr(net_guard, "guarded_session", Session)
        monkeypatch.setattr(screen_mod, "_fetch_public_chain",
                            lambda *args: (release.wait(10), ("active", "", ""))[1])
        monkeypatch.setattr(screen_mod, "_PUBLIC_FETCH_SECONDS", 0.5)
        started = time.monotonic()
        got = screen_mod.fetch_and_classify("https://jobs.example/job", public_only=True)
        assert time.monotonic() - started < 2
        assert got == ("uncertain",
                       "request error: the page took longer than 0.5 seconds to load", "")
        assert aborted == [True]

    def test_a_refusal_from_the_worker_still_reaches_the_caller(self, monkeypatch):
        def refuse(*args):
            raise BlockedURL(net_guard.R_INTERNAL)
        monkeypatch.setattr(screen_mod, "_fetch_public_chain", refuse)
        with pytest.raises(BlockedURL) as exc:
            screen_mod.fetch_and_classify("https://jobs.example/job", public_only=True)
        assert exc.value.reason == net_guard.R_INTERNAL

    def test_a_page_under_the_cap_is_read_whole(self, monkeypatch):
        page = "<html><body>" + "y" * 300_000 + "<button>Apply now</button></body></html>"
        headers = {"Content-Encoding": "gzip", "Content-Type": "text/html; charset=utf-8"}
        with http_server({"/job": (200, headers, gzip.compress(page.encode()))}) as (base, _):
            self._allow(monkeypatch, base)
            got = screen_mod.fetch_and_classify(base + "/job", timeout=5, public_only=True)
        assert got == ("active", "apply control visible", page)

    @pytest.mark.parametrize("layers", [1, 2, 3])
    def test_deflate_that_unpacks_to_nothing_ends_on_its_own(self, monkeypatch, layers):
        """urllib3's deflate decoder held every byte it was given until it
        produced output, inside one read where neither the cap nor the clock
        could look: one `deflate` of empty blocks buffered 52 MB in a minute,
        and behind `deflate, deflate` the worker outlived the deadline by half
        a minute at forty times the cap, decompressing bytes already read,
        where the abort had no socket read to stop. Each stage now hands on at
        most four times the cap, so the fetch ends by itself, long before the
        deadline, having held a few hundred KB."""
        cap = 256 << 10
        monkeypatch.setattr(screen_mod, "_MAX_PUBLIC_BODY_BYTES", cap)
        monkeypatch.setattr(screen_mod, "_PUBLIC_FETCH_SECONDS", 10)
        # One layer is sent without end, so only the socket's share stops it;
        # behind more, a few KB on the wire unpack to 32 MB, far past the 1 MB
        # any stage may hand on.
        payload = None if layers == 1 else _empty_deflate(layers, 32 << 20)

        def send(handler, stop):
            handler.send_response(200)
            handler.send_header("Content-Encoding", ", ".join(["deflate"] * layers))
            if payload is not None:
                handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            try:
                if payload is not None:
                    handler.wfile.write(payload)
                else:
                    handler.wfile.write(b"\x78\x9c")
                    while not stop.is_set():
                        handler.wfile.write(EMPTY_BLOCKS)
            except OSError:
                pass  # the fetch stopped reading, as it should

        before = set(_guarded_fetch_threads())
        with scripted_server(send) as (base, _):
            self._allow(monkeypatch, base)
            started = time.monotonic()
            (result, reason, body), peak = _peak_bytes(
                lambda: screen_mod.fetch_and_classify(base + "/job", timeout=5, public_only=True))
            elapsed = time.monotonic() - started
        assert body == "", reason
        assert "took longer" not in reason
        assert elapsed < 5
        assert peak < 4 << 20
        assert [t for t in _guarded_fetch_threads() if t not in before] == []

    def test_a_decoder_looks_at_the_clock_between_its_own_reads(self):
        """Behind one socket read that unpacks to a great deal, a decoder can
        spin on input that unpacks to nothing with no socket read at all — the
        `deflate, deflate, deflate` worker that ran on two minutes past its
        deadline. So every stage looks at the clock, not just the socket."""
        class Endless:
            def read(self, n):
                return EMPTY_BLOCKS

        inflate = screen_mod._Inflate(Endless(), "deflate", time.monotonic() + 0.3, 1 << 62)
        started = time.monotonic()
        with pytest.raises(requests.Timeout):
            inflate.read(1024)
        assert time.monotonic() - started < 2

    def test_a_decoder_hands_on_no_more_than_its_share(self):
        """A decoder between two others can unpack without end — into empty
        blocks for the one after it, which then never produces a byte — so
        each stops at its share, as the socket does, rather than at the
        clock. A bare deflate stream of stored blocks that never ends."""
        data = b"x" * 60_000
        block = b"\x00" + struct.pack("<HH", len(data), len(data) ^ 0xFFFF) + data

        class Endless:
            def read(self, n):
                return block

        inflate = screen_mod._Inflate(Endless(), "deflate", time.monotonic() + 5, 100_000)
        total = 0
        while chunk := inflate.read(64 << 10):
            total += len(chunk)
        assert total == 100_000

    PAGE = "<html><body>" + "lorem ipsum dolor " * 20_000 + "<button>Apply now</button></body></html>"

    @pytest.mark.parametrize("coding, encode", [
        ("deflate", lambda b: _deflate(b, wrapped=True)),
        ("deflate", lambda b: _deflate(b, wrapped=False)),
        ("x-gzip", gzip.compress),
        ("gzip, deflate", lambda b: _deflate(gzip.compress(b), wrapped=True)),
        ("gzip, gzip, gzip, gzip, gzip",
         lambda b: gzip.compress(gzip.compress(gzip.compress(gzip.compress(gzip.compress(b)))))),
        ("gzip", lambda b: gzip.compress(b[:1000]) + gzip.compress(b[1000:])),
        ("gzip", lambda b: gzip.compress(b) + b"\x00\x00 trailing bytes"),
        ("identity", lambda b: b),
        ("utf-8", lambda b: b),
    ], ids=["deflate-zlib", "deflate-bare", "x-gzip", "two-codings", "five-codings",
            "two-gzip-members", "gzip-then-junk", "identity", "unknown-coding"])
    def test_a_page_reads_as_the_unguarded_fetch_reads_it(self, monkeypatch, coding, encode):
        """The guard unpacks its own bodies now, so it is held to what urllib3
        makes of the same bytes on the unguarded path: bare deflate under the
        name `deflate`, gzip members one after another, junk after a complete
        member ignored, and a coding nobody defines passed over."""
        headers = {"Content-Encoding": coding, "Content-Type": "text/html; charset=utf-8"}
        with http_server({"/job": (200, headers, encode(self.PAGE.encode()))}) as (base, _):
            self._allow(monkeypatch, base)
            guarded = screen_mod.fetch_and_classify(base + "/job", timeout=5, public_only=True)
            unguarded = screen_mod.fetch_and_classify(base + "/job", timeout=5)
        assert guarded == ("active", "apply control visible", self.PAGE)
        assert unguarded == guarded

    @pytest.mark.parametrize("coding, wbits", [
        ("deflate", -zlib.MAX_WBITS),
        ("gzip", 16 + zlib.MAX_WBITS),
    ])
    def test_output_the_decoder_holds_back_at_the_end_is_not_lost(self, coding, wbits):
        """Asked for a few bytes at a time, zlib can take in the last of its
        input and still hold output back — a long match half copied — so a
        call that filled its output is followed by another before the stream
        is called over. Whether a stream ends that way is a matter of where
        its last match falls in its last byte, so it is cut at every byte, and
        each cut read in 7-byte pieces must give what zlib gives the same
        bytes all at once — a body cut short, by a connection that closed
        early, is read as far as it goes."""
        page = b"".join(bytes([65 + i % 26]) * (50 + 37 * i % 200) for i in range(40))
        whole = (_deflate(page, wrapped=False) if coding == "deflate"
                 else gzip.compress(page))

        class Pieces:
            def __init__(self, data):
                self.data, self.pos = data, 0

            def read(self, n):
                chunk = self.data[self.pos:self.pos + min(n, 7)]
                self.pos += len(chunk)
                return chunk

        lost = []
        for cut in range(2, len(whole) + 1):
            inflate = screen_mod._Inflate(Pieces(whole[:cut]), coding,
                                          time.monotonic() + 30, 1 << 30)
            got = bytearray()
            while chunk := inflate.read(7):
                got += chunk
            if bytes(got) != zlib.decompressobj(wbits).decompress(whole[:cut]):
                lost.append(cut)
        assert lost == []

    def test_more_codings_than_urllib3_allows_are_refused(self, monkeypatch):
        payload = APPLY_PAGE.encode()
        for _ in range(6):
            payload = gzip.compress(payload)
        headers = {"Content-Encoding": ", ".join(["gzip"] * 6)}
        with http_server({"/job": (200, headers, payload)}) as (base, _):
            self._allow(monkeypatch, base)
            got = screen_mod.fetch_and_classify(base + "/job", timeout=5, public_only=True)
        assert got == ("uncertain", "request error: the page is compressed 6 times over", "")

    def test_a_body_that_is_not_what_it_says_is_unreadable(self, monkeypatch):
        with http_server({"/job": (200, {"Content-Encoding": "gzip"}, APPLY_PAGE)}) as (base, _):
            self._allow(monkeypatch, base)
            got = screen_mod.fetch_and_classify(base + "/job", timeout=5, public_only=True)
        assert got == ("uncertain", "request error: the page is marked gzip-compressed "
                                    "but could not be unpacked", "")

    def test_it_asks_only_for_the_codings_it_unpacks(self, monkeypatch):
        # requests adds br and zstd to its default whenever their modules are
        # installed, and a server is entitled to answer in either.
        monkeypatch.setattr(requests.utils, "DEFAULT_ACCEPT_ENCODING", "gzip, deflate, br, zstd")
        asked = []

        def record(handler, stop):
            asked.append(handler.headers.get("Accept-Encoding"))
            payload = APPLY_PAGE.encode()
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)

        with scripted_server(record) as (base, _):
            self._allow(monkeypatch, base)
            got = screen_mod.fetch_and_classify(base + "/job", timeout=5, public_only=True)
        assert got == ("active", "apply control visible", APPLY_PAGE)
        assert asked == ["gzip, deflate"]


class TestGuardedSessionNeverFollows:
    def test_a_redirect_comes_back_as_itself_unread(self, monkeypatch):
        monkeypatch.setattr(net_guard, "_check_peer", lambda sock: None)
        routes = {"/old": (302, {**BOMB_HEADERS, "Location": "/job"}, _gzip_bomb(16 << 20)),
                  "/job": (200, {}, APPLY_PAGE)}
        with http_server(routes) as (base, hits):
            _allow_port(monkeypatch, int(base.rsplit(":", 1)[1]))
            session = net_guard.guarded_session()
            try:
                resp = session.get(base + "/old", timeout=3, stream=True)
                assert resp.status_code == 302
                assert session.get_redirect_target(resp) == "/job"
                assert resp.raw.tell() == 0     # not a byte of the body read
                assert resp.next is None
                resp.close()
            finally:
                session.close()
        assert hits == ["/old"]


class TestOpenedSockets:
    @linux_shutdown
    def test_abort_ends_a_read_blocked_on_another_descriptor(self):
        opened = net_guard._OpenedSockets()
        ours, theirs = socket.socketpair()
        with ours, theirs:
            opened.add(ours)
            got = []
            reader = threading.Thread(target=lambda: got.append(ours.recv(10)))
            reader.start()
            time.sleep(0.1)
            opened.abort()
            reader.join(3)
            assert not reader.is_alive()
            assert got == [b""]

    def test_a_connection_made_after_the_abort_is_closed(self):
        opened = net_guard._OpenedSockets()
        opened.abort()
        ours, theirs = socket.socketpair()
        with theirs:
            with pytest.raises(ConnectionAbortedError):
                opened.add(ours)
            assert ours.fileno() == -1

    def test_close_releases_the_duplicates(self):
        opened = net_guard._OpenedSockets()
        ours, theirs = socket.socketpair()
        with ours, theirs:
            opened.add(ours)
            dup = opened._dups[0]
            opened.close()
            assert dup.fileno() == -1 and opened._dups == []
            assert ours.fileno() != -1   # the caller's own socket is the caller's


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
