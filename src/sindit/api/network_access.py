"""Which browser origins may call the API (CORS), and which peers may give the
client's address and scheme (``X-Forwarded-For``, ``X-Forwarded-Proto``), set
in the environment (BE-70, decision 8). Both default to none: the bundled
frontend calls the API from its server, not from the browser, and without a
trusted proxy the address and scheme are those of the connection.

A value the backend cannot use stops the start with an error naming the
variable and the entry's position; a wildcard (``*``) is refused in both.
"""

import ipaddress
import re
from urllib.parse import SplitResult, urlsplit

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import MutableHeaders
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from sindit.util.environment_and_configuration import get_environment_variable

CORS_ALLOWED_ORIGINS = "CORS_ALLOWED_ORIGINS"
TRUSTED_PROXIES = "TRUSTED_PROXIES"
# The request header naming the workspace of a request (X-06, decision 12).
WORKSPACE_HEADER = "X-Workspace"

_DEFAULT_PORTS = {"http": 80, "https": 443}
# Lower-case labels of letters, digits, underscores and inner hyphens (a
# non-ASCII name in its punycode form, as browsers send it), with an optional
# final dot (kept: browsers send it, so it is another origin); also matches
# an IPv4 address.
_LABEL = r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?"
_DNS_NAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})*\.?")


class InvalidNetworkSetting(ValueError):
    """An entry of CORS_ALLOWED_ORIGINS or TRUSTED_PROXIES the backend cannot
    use."""


def _entries(value: str | None) -> list[tuple[int, str]]:
    """The non-empty comma-separated entries of a value, with their 1-based
    position."""
    entries = [entry.strip() for entry in (value or "").split(",")]
    return [(n, entry) for n, entry in enumerate(entries, 1) if entry]


def _host(parts: SplitResult) -> str | None:
    """The host of an origin as a browser writes it: a DNS name or IPv4
    address in lower case, an IPv6 address compressed in brackets; None for
    anything else (an IPvFuture literal, a zone id, other characters)."""
    host = parts.hostname
    if not host:
        return None
    if parts.netloc.startswith("["):
        if "%" in host:
            return None
        try:
            return f"[{ipaddress.IPv6Address(host).compressed}]"
        except ValueError:
            return None
    return host if _DNS_NAME.fullmatch(host) else None


def _origin(entry: str) -> str | None:
    """The origin as a browser sends it (lower-case scheme and host, no
    default port), or None for anything else."""
    if "*" in entry or any(c.isspace() for c in entry):
        return None
    try:
        parts = urlsplit(entry)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme not in _DEFAULT_PORTS
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or entry.endswith(("?", "#"))
    ):
        return None
    host = _host(parts)
    if host is None:
        return None
    origin = f"{parts.scheme}://{host}"
    if port is not None and port != _DEFAULT_PORTS[parts.scheme]:
        origin += f":{port}"
    return origin


def parse_allowed_origins(value: str | None) -> list[str]:
    """The origins of CORS_ALLOWED_ORIGINS: comma-separated
    ``scheme://host[:port]`` (http or https), none when unset or empty."""
    origins = []
    for position, entry in _entries(value):
        origin = _origin(entry)
        if origin is None:
            raise InvalidNetworkSetting(
                f"{CORS_ALLOWED_ORIGINS} entry {position} is not an origin"
                " (http:// or https://host[:port], no path; '*' is not allowed)"
            )
        if origin not in origins:
            origins.append(origin)
    return origins


def parse_trusted_proxies(value: str | None) -> list[str]:
    """The addresses and networks of TRUSTED_PROXIES: comma-separated IP
    addresses or CIDR networks, none when unset or empty."""
    proxies = []
    for position, entry in _entries(value):
        try:
            if "/" in entry:
                proxy = str(ipaddress.ip_network(entry))
            else:
                proxy = str(ipaddress.ip_address(entry))
        except ValueError:
            raise InvalidNetworkSetting(
                f"{TRUSTED_PROXIES} entry {position} is not an IP address or"
                " network (no host names; '*' is not allowed)"
            ) from None
        if proxy not in proxies:
            proxies.append(proxy)
    return proxies


class VaryOnWorkspace:
    """Adds ``X-Workspace`` to every answer's ``Vary`` header (keeping the
    entries CORS adds, such as ``Origin``): the answer depends on the
    workspace the request names, so a cache must not give one tab's answer
    to a request for another workspace."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_varying(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).add_vary_header(WORKSPACE_HEADER)
            await send(message)

        await self.app(scope, receive, send_varying)


def install_cors_and_proxies(
    app: FastAPI, origins: list[str], proxies: list[str]
) -> None:
    """Add the CORS and proxy header middleware. Call after
    ``install_error_handlers``, so error answers get CORS headers too.

    Only a listed origin gets CORS allow headers; a preflight from another
    origin is refused (400). ``X-Forwarded-For`` and ``X-Forwarded-Proto``
    are read only on connections from a listed proxy; with none, never.
    Every answer varies on ``X-Workspace`` (``VaryOnWorkspace``)."""
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "PUT"],
        allow_headers=["*"],
    )
    # Outside CORS, so it adds to the Vary header CORS sets.
    app.add_middleware(VaryOnWorkspace)
    # Added last, so it runs first: also a preflight CORS answers itself is
    # logged with the client's address.
    if proxies:
        app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=proxies)


def install_from_environment(app: FastAPI) -> None:
    """``install_cors_and_proxies`` with CORS_ALLOWED_ORIGINS and
    TRUSTED_PROXIES."""
    install_cors_and_proxies(
        app,
        parse_allowed_origins(
            get_environment_variable(CORS_ALLOWED_ORIGINS, optional=True)
        ),
        parse_trusted_proxies(get_environment_variable(TRUSTED_PROXIES, optional=True)),
    )
