"""Which browser origins may call the API (CORS), and which peers may give the
client's address and scheme (``X-Forwarded-For``, ``X-Forwarded-Proto``), set
in the environment (BE-70, decision 8). Both default to none: the bundled
frontend calls the API from its server, not from the browser, and without a
trusted proxy the address and scheme are those of the connection.

A value the backend cannot use stops the start with an error naming the
variable and the entry's position; a wildcard (``*``) is refused in both.
"""

import ipaddress
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from sindit.util.environment_and_configuration import get_environment_variable

CORS_ALLOWED_ORIGINS = "CORS_ALLOWED_ORIGINS"
TRUSTED_PROXIES = "TRUSTED_PROXIES"

_DEFAULT_PORTS = {"http": 80, "https": 443}


class InvalidNetworkSetting(ValueError):
    """An entry of CORS_ALLOWED_ORIGINS or TRUSTED_PROXIES the backend cannot
    use."""


def _entries(value: str | None) -> list[tuple[int, str]]:
    """The non-empty comma-separated entries of a value, with their 1-based
    position."""
    entries = [entry.strip() for entry in (value or "").split(",")]
    return [(n, entry) for n, entry in enumerate(entries, 1) if entry]


def _origin(entry: str) -> str | None:
    """The origin as a browser sends it (lower-case scheme and host, no
    default port), or None for anything else."""
    if "*" in entry or any(c.isspace() for c in entry):
        return None
    parts = urlsplit(entry)
    try:
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme not in _DEFAULT_PORTS
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or entry.endswith(("?", "#"))
    ):
        return None
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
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


def install_cors_and_proxies(
    app: FastAPI, origins: list[str], proxies: list[str]
) -> None:
    """Add the proxy header and CORS middleware. Call after
    ``install_error_handlers``, so error answers get CORS headers too.

    Only a listed origin gets CORS allow headers; a preflight from another
    origin is refused (400). ``X-Forwarded-For`` and ``X-Forwarded-Proto``
    are read only on connections from a listed proxy; with none, never."""
    if proxies:
        app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=proxies)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "PUT"],
        allow_headers=["*"],
    )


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
