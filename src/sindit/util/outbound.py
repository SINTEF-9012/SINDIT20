"""Where the backend may connect for a user (B5.3: BE-69, decision 7).

Users configure the destinations of connections (MQTT, InfluxDB, PostgreSQL,
S3), of AI deployments (``endpointUrl``) and of dataspaces (the EDC
management ``endpoint``). The backend connects to them, so without a limit a
user could reach what only the backend can: GraphDB, the vault, other
services on its network, a cloud metadata service.

By default a destination must be globally routable: loopback, private,
link-local (cloud metadata at 169.254.169.254), unique-local, shared (CGNAT,
also metadata at 100.100.100.200), multicast and reserved addresses are
refused, also when embedded in an IPv6 address. ``OUTBOUND_ALLOWED_NETWORKS``
(comma-separated IP addresses, CIDR networks and host names) allows more: an
address in a listed network, or a host configured by a listed name, whatever
it resolves to. ``*`` and ``/0`` networks are refused: a malformed value
stops the start.

A host name is checked on every address it resolves to, and the connection
is made to a checked address (no second lookup) where the client allows it:
HTTP clients built on urllib3 (``requests``, InfluxDB, S3) and MQTT; the
PostgreSQL driver connects to the checked address too. A destination is also
checked before its runtime is built, so a refused one never starts. Through
a proxy, the configured destination is checked before connecting, and the
proxy's own address when connecting.

A refusal raises ``DestinationRefused``; its text names neither the host nor
the address (B4.2), so it is logged as it is.
"""

import functools
import ipaddress
import re
import socket
import sys
import threading
from urllib.parse import urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection
from urllib3.exceptions import (
    ConnectTimeoutError,
    NameResolutionError,
    NewConnectionError,
)
from urllib3.util import connection as urllib3_connection

from sindit.util.environment_and_configuration import get_environment_variable
from sindit.util.log import LogSafe

OUTBOUND_ALLOWED_NETWORKS = "OUTBOUND_ALLOWED_NETWORKS"

HTTP_SCHEMES = ("http", "https")
_DEFAULT_PORT = {"http": 80, "https": 443}

# Lower-case labels of letters, digits, underscores and inner hyphens, with
# an optional final dot (a non-ASCII name in its punycode form).
_LABEL = r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?"
_DNS_NAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})*\.?")

# NAT64 well-known prefix: its last 32 bits are the IPv4 address reached.
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")


class DestinationRefused(LogSafe, ValueError):
    """An outbound destination the policy does not allow, or one that is not
    a host or URL the backend connects to. The text says which rule refused
    it, never the host or address."""


class InvalidOutboundSetting(ValueError):
    """An entry of OUTBOUND_ALLOWED_NETWORKS the backend cannot use."""


def _entries(value: str | None) -> list[tuple[int, str]]:
    entries = [entry.strip() for entry in (value or "").split(",")]
    return [(n, entry) for n, entry in enumerate(entries, 1) if entry]


def _name(value: str) -> str | None:
    """A DNS name in lower case without its final dot, or None."""
    name = value.lower()
    if not name.isascii() or not _DNS_NAME.fullmatch(name):
        return None
    return name.rstrip(".")


def _ip(value: str):
    """An IP address (an IPv6 one with or without brackets), or None."""
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


class OutboundPolicy:
    """Globally routable addresses, plus ``networks`` and hosts configured by
    one of ``names`` (lower case, no final dot)."""

    def __init__(self, networks=(), names=()):
        self.networks = tuple(networks)
        self.names = frozenset(names)

    @classmethod
    def parse(cls, value: str | None) -> "OutboundPolicy":
        """The policy of an OUTBOUND_ALLOWED_NETWORKS value; nothing more
        than the default when unset or empty."""
        networks, names = [], []
        for position, entry in _entries(value):
            try:
                network = ipaddress.ip_network(entry)
            except ValueError:
                network = None
            if network is not None and network.prefixlen > 0:
                if network not in networks:
                    networks.append(network)
                continue
            name = None if network is not None or "*" in entry else _name(entry)
            if name is None or _ip(name) is not None:
                raise InvalidOutboundSetting(
                    f"{OUTBOUND_ALLOWED_NETWORKS} entry {position} is not an IP"
                    " address, a CIDR network (host bits zero) or a host name"
                    " ('*' and '/0' are not allowed)"
                )
            names.append(name)
        return cls(networks, names)

    def allows_name(self, name: str) -> bool:
        return name in self.names

    def allows_address(self, address) -> bool:
        if _listed(address, self.networks):
            return True
        return _globally_routable(address)


def _embedded_ipv4(address) -> list:
    """The IPv4 addresses an IPv6 address carries (mapped, 6to4, Teredo,
    NAT64): a connection to it can reach them."""
    if address.version != 6:
        return []
    embedded = [address.ipv4_mapped, address.sixtofour]
    if address.teredo is not None:
        embedded.append(address.teredo[1])
    if address in _NAT64:
        embedded.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    return [ip for ip in embedded if ip is not None]


def _listed(address, networks) -> bool:
    candidates = [address] + _embedded_ipv4(address)
    return any(ip in network for ip in candidates for network in networks)


def _globally_routable(address) -> bool:
    # ``is_global`` alone lets IPv6 site-local (fec0::/10) and some reserved
    # ranges through, depending on the Python version.
    if (
        not address.is_global
        or address.is_multicast
        or address.is_reserved
        or address.is_private
        or getattr(address, "is_site_local", False)
    ):
        return False
    return all(_globally_routable(ip) for ip in _embedded_ipv4(address))


# Host lookups (tests replace it).
_getaddrinfo = socket.getaddrinfo

_policy: OutboundPolicy | None = None
_policy_lock = threading.Lock()


def configure_from_environment() -> OutboundPolicy:
    """Read OUTBOUND_ALLOWED_NETWORKS (at startup: a malformed value raises
    ``InvalidOutboundSetting`` and stops it)."""
    global _policy
    policy = OutboundPolicy.parse(
        get_environment_variable(OUTBOUND_ALLOWED_NETWORKS, optional=True)
    )
    with _policy_lock:
        _policy = policy
    return policy


def set_policy(policy: OutboundPolicy | None) -> None:
    """Use ``policy`` (None: read the environment on next use)."""
    global _policy
    with _policy_lock:
        _policy = policy


def current_policy() -> OutboundPolicy:
    with _policy_lock:
        policy = _policy
    return policy if policy is not None else configure_from_environment()


def host_name(host) -> str:
    """``host`` as the backend looks it up: a DNS name (lower case) or an IP
    address. Anything else (empty, a socket path, a list of hosts, other
    characters) is refused."""
    value = str(host or "").strip()
    ip = _ip(value)
    if ip is not None:
        return str(ip)
    name = _name(value)
    if not name:
        raise DestinationRefused("The destination is not a host name or IP address")
    return name


def url_host(url, schemes=HTTP_SCHEMES) -> tuple[str, int]:
    """The host and port of ``url``: an absolute URL with one of ``schemes``
    and a host (``DestinationRefused`` otherwise)."""
    try:
        parts = urlsplit(str(url or "").strip())
        port = parts.port
    except ValueError:
        raise DestinationRefused("The destination is not a valid URL") from None
    scheme = parts.scheme.lower()
    if scheme not in schemes:
        raise DestinationRefused(
            "The destination's URL scheme is not allowed (" + ", ".join(schemes) + ")"
        )
    if not parts.hostname:
        raise DestinationRefused("The destination URL has no host")
    if port is None:
        port = 443 if scheme == "https" else 80
    return host_name(parts.hostname), port


def host_of(value) -> str:
    """The host of a connection's ``host`` setting: a host name, an IP
    address or an http(s) URL (InfluxDB and S3 take one)."""
    text = str(value or "").strip()
    if "://" in text:
        return url_host(text)[0]
    return host_name(text)


def checked_addresses(host, port=None) -> list[tuple]:
    """The ``getaddrinfo`` entries (TCP) of ``host``, each allowed by the
    policy; ``DestinationRefused`` if one is not. A lookup that fails raises
    ``socket.gaierror``."""
    name = host_name(host)
    infos = _getaddrinfo(name, port, type=socket.SOCK_STREAM)
    policy = current_policy()
    if not policy.allows_name(name):
        for info in infos:
            address = ipaddress.ip_address(info[4][0])
            if not policy.allows_address(address):
                raise DestinationRefused(
                    "The destination's address is not allowed (loopback,"
                    " private, link-local or another non-public network;"
                    f" see {OUTBOUND_ALLOWED_NETWORKS})"
                )
    return infos


def check_host(host, port=None) -> None:
    """Refuse ``host`` if one of its addresses is not allowed. A name that
    does not resolve now is not refused: connecting to it fails, or is
    checked again then."""
    try:
        checked_addresses(host, port)
    except (socket.gaierror, UnicodeError):
        pass


def check_url(url, schemes=HTTP_SCHEMES) -> None:
    """Refuse ``url`` unless it is an absolute URL with one of ``schemes``
    whose host is allowed (``check_host``)."""
    host, port = url_host(url, schemes)
    check_host(host, port)


def check_configured(value, url: bool = False, bare: bool = False) -> None:
    """For a save route: refuse a configured host (or http(s) URL, as a
    connection's ``host`` can be; with ``bare`` a host only) or, with
    ``url``, an endpoint URL, before it is stored. An empty value is left
    to the runtime."""
    if not str(value or "").strip():
        return
    if url:
        check_url(value)
    elif bare:
        check_host(host_name(value))
    else:
        check_host(host_of(value))


def open_connection(host, port, connect, errors=(OSError,)):
    """``connect(address, port)`` to each address of ``host`` in turn,
    after all are checked (``checked_addresses``); the first that succeeds.
    The last of ``errors`` is raised if none does."""
    last = None
    seen = set()
    for info in checked_addresses(host, port):
        address = info[4][0]
        if address in seen:
            continue
        seen.add(address)
        try:
            return connect(address, port)
        except errors as e:
            last = e
    if last is None:
        raise OSError("The destination has no address")
    raise last


# ------------------------------------------------------------------ urllib3


class _CheckedConnect:
    """For urllib3 connections: connect to a checked address of the host
    (``open_connection``), raising what urllib3 raises for its own
    connections; a refused one raises ``DestinationRefused``, which urllib3
    neither wraps nor retries."""

    def _new_conn(self):
        def connect(address, port):
            return urllib3_connection.create_connection(
                (address, port),
                self.timeout,
                source_address=self.source_address,
                socket_options=self.socket_options,
            )

        try:
            sock = open_connection(self._dns_host, self.port, connect)
        except socket.gaierror as e:
            raise NameResolutionError(self.host, self, e) from e
        except socket.timeout as e:
            raise ConnectTimeoutError(
                self,
                f"Connection to {self.host} timed out. (connect timeout="
                f"{self.timeout})",
            ) from e
        except OSError as e:
            raise NewConnectionError(
                self, f"Failed to establish a new connection: {e}"
            ) from e
        sys.audit("http.client.connect", self, self.host, self.port)
        return sock


@functools.cache
def _checked_pool(pool_class):
    connection_class = pool_class.ConnectionCls
    if issubclass(connection_class, _CheckedConnect):
        return pool_class
    if (
        not issubclass(connection_class, HTTPConnection)
        or connection_class._new_conn is not HTTPConnection._new_conn
    ):
        # Connects in its own way (a SOCKS proxy): not checked, so not used.
        raise TypeError("Not a urllib3 connection class that can be checked")
    checked = type(
        f"Checked{connection_class.__name__}", (_CheckedConnect, connection_class), {}
    )
    return type(
        f"Checked{pool_class.__name__}", (pool_class,), {"ConnectionCls": checked}
    )


def checked_pool_classes(pool_classes: dict) -> dict:
    """``pool_classes`` (scheme to urllib3 pool class) with connections
    that check their destination (``_CheckedConnect``)."""
    return {scheme: _checked_pool(cls) for scheme, cls in pool_classes.items()}


def guard_pool_manager(manager):
    """Make the connections of a urllib3 ``PoolManager`` check their
    destination; returns it. Pools made before are dropped."""
    classes = manager.pool_classes_by_scheme
    if all(issubclass(c.ConnectionCls, _CheckedConnect) for c in classes.values()):
        return manager
    manager.clear()
    manager.pool_classes_by_scheme = checked_pool_classes(classes)
    return manager


class _CheckedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        guard_pool_manager(self.poolmanager)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        # A proxy resolves the destination itself, past the policy.
        raise DestinationRefused("User destinations are not reached through a proxy")


def _origin(url) -> tuple:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or "").lower(), parts.port or _DEFAULT_PORT[scheme]


def _same_origin(url, target) -> bool:
    """Whether ``target`` is on the origin of ``url``, or on its https
    upgrade (same host, default ports)."""
    scheme, host, port = _origin(url)
    new_scheme, new_host, new_port = _origin(target)
    if new_host != host:
        return False
    if (new_scheme, new_port) == (scheme, port):
        return True
    return (scheme, port, new_scheme, new_port) == ("http", 80, "https", 443)


class CheckedSession(requests.Session):
    """A ``requests`` session for user-configured destinations: only http
    and https, connected directly (environment proxies are not used: a
    proxy would resolve the destination itself); the URL is checked before
    it is requested and every connection when it is made. A redirect is
    followed only on the same origin (or its https upgrade), so headers such
    as an API key and a re-sent body reach no other server, and only to an
    allowed destination."""

    def __init__(self):
        super().__init__()
        adapter = _CheckedAdapter()
        self.mount("http://", adapter)
        self.mount("https://", adapter)

    def request(self, method, url, *args, **kwargs):
        check_url(url)
        return super().request(method, url, *args, **kwargs)

    def merge_environment_settings(self, url, proxies, stream, verify, cert):
        settings = super().merge_environment_settings(
            url, proxies, stream, verify, cert
        )
        settings["proxies"] = {}
        return settings

    def rebuild_proxies(self, prepared_request, proxies):
        prepared_request.headers.pop("Proxy-Authorization", None)
        return {}

    def get_redirect_target(self, resp):
        target = super().get_redirect_target(resp)
        if target:
            url = urljoin(resp.url, target)
            check_url(url)
            if not _same_origin(resp.url, url):
                raise DestinationRefused(
                    "A redirect to another host or port is not followed"
                )
        return target


class _CheckedRequests:
    """``requests``' functions (``get``, ``post``, ...), each through a new
    ``CheckedSession``, as ``requests.get`` uses a new session."""

    @staticmethod
    def request(method, url, **kwargs):
        with CheckedSession() as session:
            return session.request(method, url, **kwargs)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self.request("PUT", url, **kwargs)

    def patch(self, url, **kwargs):
        return self.request("PATCH", url, **kwargs)

    def delete(self, url, **kwargs):
        return self.request("DELETE", url, **kwargs)


checked_requests = _CheckedRequests()
