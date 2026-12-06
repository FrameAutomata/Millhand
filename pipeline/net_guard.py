"""Keep a server-side fetch of a person-supplied URL off the home network.

A hosted board runs on a household server where other services listen on
loopback and private addresses — a password vault, a photo library, loopback
APIs with no authentication of their own — and what the board fetches is fed to
an LLM and echoed back in a report the person reads. So a link someone pastes
must not be a way to read those services. Only the hosted owner mode asks for
this (`screen.fetch_and_classify(..., public_only=True)`); the pipeline and the
local UI fetch exactly as they always have.

"Public" is narrower than Python's `is_global`, because a home network on IPv6
is not private: the server and every device beside it hold global addresses in
the ISP's prefix. So an address is also refused when it is in one of the
server's own IPv6 networks (`_local_networks`, read from the kernel on every
check, so it covers the server's own addresses and the LAN's /64 wherever the
address came from SLAAC), or in a network the operator lists in
`MILLHAND_FETCH_DENY` — the delegated prefix (a /56 or /48 no interface on the
server carries, which is what a DHCPv6-only LAN needs) and the household's
public IPv4 address, which a router doing hairpin NAT may answer itself on
80/443. Neither covers a LAN device whose global address is outside every
prefix the server holds and every network listed — on a DHCPv6-only LAN, where
the server's own address is a /128, that is every other device until the
delegated prefix is listed — so a host that cannot list it should take IPv6
away from the board instead.

Two checks, because one cannot close the gap alone. `check_url` refuses a link
before any request: the wrong scheme, credentials in it, an unusual port, or a
host that resolves to ANY non-public address. But the connection resolves the
host again, and a hostile DNS server can answer the second lookup differently
(DNS rebinding), so `guarded_session` also checks the address each new TCP
connection actually reached, closing it before a byte is sent. Every rule is
judged on addresses, never on how the host is spelled, so `127.1`,
`2130706433` and `[::ffff:127.0.0.1]` cannot slip past a string match, and a
parser that reads a URL differently from ours still meets the connect-time
check.

Standard library only at import time: the UI imports `pipeline.screen`, which
imports this, and a hosted board's runtime may not have `requests` at all.
`requests` and `urllib3` are imported inside the functions that need them.
"""

import ipaddress
import os
import socket
import threading
from functools import lru_cache
from urllib.parse import urlsplit

# Read by people with no terminal, who cannot fix most of these, so each says
# what happened in one sentence and, where they can act, what to do.
R_INTERNAL = "That link points to an address inside this network, so the server won't open it."
R_SCHEME = "Only http and https links can be read."
R_NOT_FOUND = "Couldn't find that website — check the link."
R_LOOKUP_DOWN = ("The server couldn't look that website up just now — try again in a few "
                 "minutes, or ask whoever runs this server if it keeps happening.")
R_MALFORMED = "That doesn't look like a complete web link — check it and try again."
R_USERINFO = "That link has a username or password in it, so the server won't open it."
R_PORT = "That link uses an unusual port number, so the server won't open it."
R_PROXY = "The server won't open links through a proxy — ask whoever runs this server."
R_SETTINGS = ("The server's list of addresses it must not open can't be read, so it won't "
              "open any link — ask whoever runs this server.")

_SCHEMES = ("http", "https")
_DEFAULT_PORTS = {"http": 80, "https": 443}

# Ports, not just addresses: the household's own public IP is a public address,
# and a router doing hairpin NAT forwards a request to it on, say, 8443 straight
# to the vault behind it. Job postings live on 80 and 443. The connection checks
# this set too, so a URL that reaches a guarded session without `check_url`
# still cannot reach a forwarded port. One constant, so check_url and the
# connection cannot disagree.
_ALLOWED_PORTS = frozenset({80, 443})

# Addresses that carry an IPv4 address inside them and reach it: NAT64's
# well-known prefix is translated by the network's gateway to the embedded
# address, which on a home network is the home LAN, and Python calls the prefix
# global. The deprecated IPv4-compatible block and SIIT's IPv4-translated block
# (RFC 2765, which Python also calls global) are caught the same way. The
# IPv4-mapped block is the plainest case and is judged as the IPv4 address
# outright (`is_public_address`); it is named here for the deny list.
_IPV4_MAPPED = ipaddress.ip_network("::ffff:0:0/96")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
_IPV4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
_EMBEDS_IPV4 = (_NAT64, _IPV4_COMPATIBLE, _IPV4_TRANSLATED)

# Linux's list of this machine's IPv6 addresses, one per line: the address as
# 32 hex digits, the interface index, the prefix length in hex, the scope, the
# flags and the interface name. Absent elsewhere, where only the operator's list
# applies. A module constant so a test can point it at a fixture.
_IF_INET6 = "/proc/net/if_inet6"

# The operator's own networks the server must not fetch from: CIDRs or bare
# addresses, separated by commas or whitespace. Read on every check, like the
# kernel's list, so the guard never holds a stale copy of either.
FETCH_DENY_ENV = "MILLHAND_FETCH_DENY"


class BlockedURL(ValueError):
    """A link the server will not open. `reason` is the sentence to show."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _local_networks() -> tuple:
    """This machine's own IPv6 networks: each address it holds, widened to the
    prefix it was configured with — a SLAAC address's /64 is the LAN segment
    the server shares with every other device on it, a DHCPv6 address's /128
    the server alone. Re-read on every call, because SLAAC's temporary
    addresses rotate. An unreadable file or line is skipped: the operator's
    list is the other half, and refusing every IPv6 host because /proc was
    hidden would refuse most job sites, since every address a name resolves to
    must pass.

    Read as bytes, because the kernel writes each interface's name as it was
    given, and a name may hold any byte but '/', ':' and whitespace. Decoded as
    text, one interface named `brü` failed the whole file and with it every
    network on every other interface — the guard open on a server whose
    networks were all perfectly readable. Only the two hex fields are used, and
    those are ASCII on every line."""
    try:
        with open(_IF_INET6, "rb") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ()
    nets = []
    for line in lines:
        fields = line.split()
        if len(fields) < 3:
            continue
        try:
            address = ipaddress.IPv6Address(int(fields[0], 16))
            nets.append(ipaddress.IPv6Network((address, int(fields[2], 16)), strict=False))
        except ValueError:
            continue
    return tuple(nets)


def _deny_networks() -> tuple:
    """The networks in MILLHAND_FETCH_DENY. Raises ValueError naming the entry
    when one is not a network: a deny list with a typo in it is a hole its
    operator believes is closed, so the guard refuses everything instead.

    An entry in IPv4-mapped form (`::ffff:203.0.113.5`, how a dual-stack
    server logs an IPv4 client, so a plausible thing to copy into the list) is
    taken as the IPv4 network it names. Kept as IPv6 it parsed and matched
    nothing, since a mapped peer is judged as its IPv4 address — the same hole
    as a typo, with nothing to say so."""
    raw = os.environ.get(FETCH_DENY_ENV, "")
    nets = []
    for entry in raw.replace(",", " ").split():
        try:
            net = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            raise ValueError(f"{FETCH_DENY_ENV}: {entry!r} is not an address or network") from None
        if net.version == 6 and net.subnet_of(_IPV4_MAPPED):
            net = ipaddress.IPv4Network(
                (net.network_address.ipv4_mapped, net.prefixlen - 96))
        nets.append(net)
    return tuple(nets)


def _internal_networks() -> tuple:
    """Every network a guarded fetch must stay out of beyond what `is_global`
    already excludes. Raises ValueError when the operator's list is unreadable."""
    return _deny_networks() + _local_networks()


def _is_public(addr, internal) -> bool:
    """The rule for one parsed address, embedded addresses already unpacked."""
    if addr.is_multicast or not addr.is_global:
        return False
    if addr.version == 6 and addr.is_site_local:
        # fec0::/10, deprecated (RFC 3879) but still routed on some old
        # networks, and Python's `is_global` does not exclude it.
        return False
    return not any(addr.version == net.version and addr in net for net in internal)


def is_public_address(ip, *, internal=None) -> bool:
    """True only for an address on the public internet, and not this server's
    own network or one the operator listed.

    `is_global` already rules out RFC 1918, loopback, link-local, unique-local,
    unspecified and the tailnet's 100.64.0.0/10 (shared address space); it does
    NOT rule out multicast or the deprecated site-local block, so those are
    excluded by hand. An IPv4-mapped IPv6 address is judged as the IPv4 address
    it reaches, since whether Python does that itself depends on the patch
    release; an address in a block that embeds an IPv4 address is judged as both.
    `internal` is `_internal_networks()`, passed by a caller judging several
    addresses at once. Anything unparseable is not public, and nor is anything
    while the operator's list is unreadable — the guard fails closed."""
    try:
        addr = ipaddress.ip_address(ip)
    except (TypeError, ValueError):
        return False
    if internal is None:
        try:
            internal = _internal_networks()
        except ValueError:
            return False
    if addr.version == 6:
        mapped = addr.ipv4_mapped
        if mapped is not None:
            addr = mapped
        elif any(addr in net for net in _EMBEDS_IPV4):
            embedded = ipaddress.IPv4Address(int(addr) & 0xFFFF_FFFF)
            if not _is_public(embedded, internal):
                return False
    return _is_public(addr, internal)


def check_url(url: str) -> None:
    """Raise BlockedURL unless `url` is safe to fetch from this server.

    Every address the host resolves to must be public, not just the first: the
    connection may use any of them. A resolution failure is a refusal too —
    there is nothing to fetch — and its sentence says whether the name or the
    lookup failed, since only the first is the person's to fix."""
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = parts.hostname
    except (TypeError, ValueError, AttributeError):
        # Not a string, or a bracketed IPv6 host that never closes.
        raise BlockedURL(R_MALFORMED) from None
    if scheme not in _SCHEMES:
        raise BlockedURL(R_SCHEME)
    if "@" in parts.netloc:
        raise BlockedURL(R_USERINFO)
    try:
        port = parts.port
    except ValueError:  # not a number, or out of range
        raise BlockedURL(R_PORT) from None
    if port is not None and port not in _ALLOWED_PORTS:
        raise BlockedURL(R_PORT)
    if not host:
        raise BlockedURL(R_MALFORMED)
    try:
        internal = _internal_networks()
    except ValueError:
        raise BlockedURL(R_SETTINGS) from None
    try:
        infos = socket.getaddrinfo(
            host, port or _DEFAULT_PORTS[scheme], type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        # EAI_AGAIN is the resolver failing, not the name: "check the link"
        # would send someone to re-check a link that was right all along.
        if exc.errno == socket.EAI_AGAIN:
            raise BlockedURL(R_LOOKUP_DOWN) from None
        raise BlockedURL(R_NOT_FOUND) from None
    except (OSError, UnicodeError, ValueError):
        # An over-long label fails IDNA encoding with a UnicodeError and an
        # embedded NUL with a ValueError.
        raise BlockedURL(R_NOT_FOUND) from None
    if not infos:
        raise BlockedURL(R_NOT_FOUND)
    if not all(is_public_address(info[4][0], internal=internal) for info in infos):
        raise BlockedURL(R_INTERNAL)


def _check_peer(sock) -> None:
    """Close `sock` and raise BlockedURL unless it is connected to a public
    address. The address comes from the socket itself, so it is the one the
    kernel actually connected to, whatever resolved it."""
    try:
        peer = sock.getpeername()[0]
    except (OSError, IndexError, TypeError):
        peer = None
    if not is_public_address(peer):
        sock.close()
        raise BlockedURL(R_INTERNAL)


class _OpenedSockets:
    """The connections one guarded session has opened, held as duplicates of
    their sockets so that another thread can stop them (`abort`).

    `shutdown` on any descriptor of a socket ends a read blocked on another, so
    this reaches what no read loop of the caller's can put a clock on: a TLS
    handshake or response headers sent a byte at a time, each byte inside the
    per-read timeout. A duplicate, because urllib3 wraps the socket it opened
    in TLS by detaching it, after which that object no longer names a socket.
    The duplicates are closed with the session, which is also when the kernel
    finally lets the connections go."""

    def __init__(self):
        self._lock = threading.Lock()
        self._dups = []
        self.aborted = False

    def add(self, sock) -> None:
        """Hold a freshly connected socket, or close it and raise if the
        session was stopped while it was connecting — a connection that took
        that long has nobody waiting for it."""
        with self._lock:
            if not self.aborted:
                try:
                    self._dups.append(sock.dup())
                    return
                except OSError:
                    sock.close()
                    raise
        sock.close()
        raise ConnectionAbortedError("the fetch was stopped")

    def abort(self) -> None:
        with self._lock:
            self.aborted = True
            dups, self._dups = self._dups, []
        for dup in dups:
            try:
                dup.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # the peer already closed it
            dup.close()

    def close(self) -> None:
        with self._lock:
            dups, self._dups = self._dups, []
        for dup in dups:
            dup.close()


@lru_cache(maxsize=None)
def _guarded_adapter_class():
    """Build the adapter class on first use, so urllib3 and requests are
    imported only by a process that fetches through the guard."""
    from requests.adapters import HTTPAdapter
    from urllib3.connection import HTTPConnection, HTTPSConnection
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

    class _PeerChecked:
        # Set on the per-adapter subclass `_bind` makes, so every connection
        # joins its own session's registry.
        _guard_sockets = None

        # `_new_conn` is where urllib3 opens the TCP socket, for plain HTTP and
        # (before the TLS handshake) for HTTPS alike, in both 1.26 and 2.x. A
        # BlockedURL raised here is a ValueError, which neither urllib3's
        # retry loop nor requests' adapter catches, so it reaches the caller
        # as itself rather than as a ConnectionError.
        def _new_conn(self):
            if self.port not in _ALLOWED_PORTS:
                raise BlockedURL(R_PORT)
            sock = super()._new_conn()
            _check_peer(sock)
            if self._guard_sockets is not None:
                self._guard_sockets.add(sock)
            return sock

    class GuardedHTTPConnection(_PeerChecked, HTTPConnection):
        pass

    class GuardedHTTPSConnection(_PeerChecked, HTTPSConnection):
        pass

    class GuardedHTTPConnectionPool(HTTPConnectionPool):
        ConnectionCls = GuardedHTTPConnection

    class GuardedHTTPSConnectionPool(HTTPSConnectionPool):
        ConnectionCls = GuardedHTTPSConnection

    def _bind(pool_cls, opened):
        conn_cls = type(pool_cls.ConnectionCls.__name__, (pool_cls.ConnectionCls,),
                        {"_guard_sockets": opened})
        return type(pool_cls.__name__, (pool_cls,), {"ConnectionCls": conn_cls})

    class GuardedAdapter(HTTPAdapter):
        def __init__(self, *args, **kwargs):
            # Before super().__init__, which is what calls init_poolmanager.
            self.opened = _OpenedSockets()
            super().__init__(*args, **kwargs)

        def init_poolmanager(self, *args, **kwargs):
            super().init_poolmanager(*args, **kwargs)
            # PoolManager copies the scheme->pool table onto the instance so
            # that a subclass or caller can swap it; this is that swap.
            self.poolmanager.pool_classes_by_scheme = {
                "http": _bind(GuardedHTTPConnectionPool, self.opened),
                "https": _bind(GuardedHTTPSConnectionPool, self.opened),
            }

        def proxy_manager_for(self, proxy, **proxy_kwargs):
            # Through a proxy the peer is the proxy, which then reaches
            # whatever it is asked to — the check above would vouch for it.
            raise BlockedURL(R_PROXY)

        def close(self):
            super().close()
            self.opened.close()

    return GuardedAdapter


@lru_cache(maxsize=None)
def _guarded_session_class():
    import requests

    class GuardedSession(requests.Session):
        def resolve_redirects(self, *args, **kwargs):
            # requests calls this even with allow_redirects=False, to fill in
            # `Response.next`, and the first thing it does with a redirect is
            # read its whole body — however large, however compressed and
            # however slowly sent, `stream=True` or not. Redirects through
            # this session are the caller's to follow, `check_url` on each.
            return iter(())

        def abort(self) -> None:
            """Stop this session's fetch from any thread: every connection it
            has opened is shut down, and one still connecting is closed as
            soon as it connects."""
            for adapter in self.adapters.values():
                opened = getattr(adapter, "opened", None)
                if opened is not None:
                    opened.abort()

    return GuardedSession


def guarded_session():
    """A `requests.Session` whose every new connection must reach a public
    address on port 80 or 443.

    It never follows a redirect, `allow_redirects` or not: a response with a
    Location comes back as itself. Its body is left unread only when the
    request passes `stream=True` — without it requests reads every body
    whole, uncapped, before returning, a redirect's included — so a caller
    reading a stranger's page passes it, as screen's guarded fetch does. Pair it
    with `check_url` on every URL, the redirects the caller follows included:
    this catches the address a connection really reached, while `check_url` is
    what refuses scheme and credentials, and refuses before anything connects.
    `abort()` stops a fetch from another thread, wherever it is blocked once a
    connection is open.

    `trust_env` is off so no `HTTP(S)_PROXY` in the server's environment routes
    around the check (and no `.netrc` hands a stranger's site credentials).
    The same switch stops `REQUESTS_CA_BUNDLE` being read, so certificates are
    verified against certifi's bundle — worth knowing before blaming a TLS
    error on the site."""
    session = _guarded_session_class()()
    session.trust_env = False
    adapter = _guarded_adapter_class()()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session
