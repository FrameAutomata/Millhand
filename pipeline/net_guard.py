"""Keep a server-side fetch of a person-supplied URL off the home network.

A hosted board runs on a household server where other services listen on
loopback and private addresses — a password vault, a photo library, loopback
APIs with no authentication of their own — and what the board fetches is fed to
an LLM and echoed back in a report the person reads. So a link someone pastes
must not be a way to read those services. Only the hosted owner mode asks for
this (`screen.fetch_and_classify(..., public_only=True)`); the pipeline and the
local UI fetch exactly as they always have.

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
import socket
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

_SCHEMES = ("http", "https")
_DEFAULT_PORTS = {"http": 80, "https": 443}

# Ports, not just addresses: the household's own public IP is a public address,
# and a router doing hairpin NAT forwards a request to it on, say, 8443 straight
# to the vault behind it. Job postings live on 80 and 443. The connection checks
# this set too, so a caller that lets requests follow redirects itself still
# cannot reach a forwarded port. One constant, so check_url and the connection
# cannot disagree.
_ALLOWED_PORTS = frozenset({80, 443})

# Addresses that carry an IPv4 address inside them and reach it: NAT64's
# well-known prefix is translated by the network's gateway to the embedded
# address, which on a home network is the home LAN, and Python calls the prefix
# global. The deprecated IPv4-compatible block is caught the same way.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


class BlockedURL(ValueError):
    """A link the server will not open. `reason` is the sentence to show."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def is_public_address(ip) -> bool:
    """True only for an address on the public internet.

    `is_global` already rules out RFC 1918, loopback, link-local, unique-local,
    unspecified and the tailnet's 100.64.0.0/10 (shared address space); it does
    NOT rule out multicast, so that is excluded by hand. An IPv4-mapped IPv6
    address is judged as the IPv4 address it reaches, since whether Python does
    that itself depends on the patch release. Anything unparseable is not
    public — the guard fails closed."""
    try:
        addr = ipaddress.ip_address(ip)
    except (TypeError, ValueError):
        return False
    if addr.version == 6:
        mapped = addr.ipv4_mapped
        if mapped is not None:
            addr = mapped
        elif addr in _NAT64 or addr in _IPV4_COMPATIBLE:
            embedded = ipaddress.IPv4Address(int(addr) & 0xFFFF_FFFF)
            if not (embedded.is_global and not embedded.is_multicast):
                return False
    return addr.is_global and not addr.is_multicast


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
    if not all(is_public_address(info[4][0]) for info in infos):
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


@lru_cache(maxsize=None)
def _guarded_adapter_class():
    """Build the adapter class on first use, so urllib3 and requests are
    imported only by a process that fetches through the guard."""
    from requests.adapters import HTTPAdapter
    from urllib3.connection import HTTPConnection, HTTPSConnection
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

    class _PeerChecked:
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
            return sock

    class GuardedHTTPConnection(_PeerChecked, HTTPConnection):
        pass

    class GuardedHTTPSConnection(_PeerChecked, HTTPSConnection):
        pass

    class GuardedHTTPConnectionPool(HTTPConnectionPool):
        ConnectionCls = GuardedHTTPConnection

    class GuardedHTTPSConnectionPool(HTTPSConnectionPool):
        ConnectionCls = GuardedHTTPSConnection

    class GuardedAdapter(HTTPAdapter):
        def init_poolmanager(self, *args, **kwargs):
            super().init_poolmanager(*args, **kwargs)
            # PoolManager copies the scheme->pool table onto the instance so
            # that a subclass or caller can swap it; this is that swap.
            self.poolmanager.pool_classes_by_scheme = {
                "http": GuardedHTTPConnectionPool,
                "https": GuardedHTTPSConnectionPool,
            }

        def proxy_manager_for(self, proxy, **proxy_kwargs):
            # Through a proxy the peer is the proxy, which then reaches
            # whatever it is asked to — the check above would vouch for it.
            raise BlockedURL(R_PROXY)

    return GuardedAdapter


def guarded_session():
    """A `requests.Session` whose every new connection must reach a public
    address on port 80 or 443.

    `trust_env` is off so no `HTTP(S)_PROXY` in the server's environment routes
    around the check (and no `.netrc` hands a stranger's site credentials).
    The same switch stops `REQUESTS_CA_BUNDLE` being read, so certificates are
    verified against certifi's bundle — worth knowing before blaming a TLS
    error on the site. Pair it with `check_url` on every URL, redirects
    included: this catches the address a connection really reached, while
    `check_url` is what refuses scheme and credentials, and refuses before
    anything connects."""
    import requests

    session = requests.Session()
    session.trust_env = False
    adapter = _guarded_adapter_class()()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session
