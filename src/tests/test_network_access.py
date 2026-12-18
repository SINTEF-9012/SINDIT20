"""CORS origins and trusted proxies come from the environment (B5.2: BE-70,
decision 8).

Before, the API allowed every origin with credentials (``allow_origins=["*"]``;
Starlette 1.x echoes the caller's ``Origin``), so any web page could script
it with a token its user held, and it took ``X-Forwarded-For`` and
``X-Forwarded-Proto`` from every client (``trusted_hosts="*"``), so a direct
client could put any address in the access log. Now only the origins in
CORS_ALLOWED_ORIGINS get CORS allow headers, and the headers are read only on
connections from TRUSTED_PROXIES; both default to none. The bundled frontend
calls the API from its server-side proxy, so it needs no origin.
"""

import ast
from pathlib import Path

import pytest
import yaml
from dotenv import dotenv_values
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from sindit.api.errors import install_error_handlers
from sindit.api.network_access import (
    CORS_ALLOWED_ORIGINS,
    TRUSTED_PROXIES,
    InvalidNetworkSetting,
    install_cors_and_proxies,
    install_from_environment,
    parse_allowed_origins,
    parse_trusted_proxies,
)

LISTED = "https://frontend.example"
UNLISTED = "https://elsewhere.example"
PROXY = "10.0.0.1"
CLIENT = "203.0.113.7"
REPO = Path(__file__).resolve().parents[2]
RUN_SINDIT = REPO / "src" / "sindit" / "run_sindit.py"
ENV_DIR = REPO / "src" / "sindit" / "environment_and_configuration"


def _app(origins, proxies):
    app = FastAPI()
    install_error_handlers(app)
    install_cors_and_proxies(app, origins, proxies)

    @app.get("/peer")
    def peer(request: Request):
        return {"host": request.client.host, "scheme": request.url.scheme}

    @app.get("/fails")
    def fails():
        raise RuntimeError("not caught by the route")

    return app


def _client(app, peer=CLIENT):
    return TestClient(app, client=(peer, 50000), raise_server_exceptions=False)


def _preflight(client, origin):
    return client.options(
        "/peer",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            # X-Workspace: each tab's workspace (X-06, decision 12).
            "Access-Control-Request-Headers": "authorization, x-workspace",
        },
    )


# --- CORS ---------------------------------------------------------------------


def test_an_unlisted_origin_gets_no_cors_allow_headers():
    client = _client(_app([LISTED], []))

    simple = client.get("/peer", headers={"Origin": UNLISTED})
    preflight = _preflight(client, UNLISTED)

    # Starlette also sends Allow-Credentials then; without Allow-Origin the
    # browser gives the page nothing.
    for response in (simple, preflight):
        assert "access-control-allow-origin" not in response.headers
    assert preflight.status_code == 400


def test_a_listed_origin_gets_cors_allow_headers():
    client = _client(_app([LISTED], []))

    simple = client.get("/peer", headers={"Origin": LISTED})
    preflight = _preflight(client, LISTED)

    assert simple.headers["access-control-allow-origin"] == LISTED
    assert simple.headers["access-control-allow-credentials"] == "true"
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == LISTED
    allowed = preflight.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed
    assert "x-workspace" in allowed


def test_every_answer_varies_on_the_workspace_and_keeps_origin():
    """The answer depends on X-Workspace (X-06), so caches must key on it; the
    Vary entry CORS adds for a listed origin stays."""
    client = _client(_app([LISTED], []))

    with_origin = client.get("/peer", headers={"Origin": LISTED})
    without = client.get("/peer")
    failed = client.get("/fails", headers={"Origin": LISTED})

    vary = [v.strip().lower() for v in with_origin.headers["vary"].split(",")]
    assert "origin" in vary and "x-workspace" in vary
    assert "x-workspace" in without.headers["vary"].lower()
    assert "x-workspace" in failed.headers["vary"].lower()


def test_no_origin_is_allowed_by_default(monkeypatch):
    monkeypatch.delenv(CORS_ALLOWED_ORIGINS, raising=False)
    monkeypatch.delenv(TRUSTED_PROXIES, raising=False)
    app = FastAPI()
    install_from_environment(app)

    @app.get("/peer")
    def peer():
        return {}

    response = _client(app).get("/peer", headers={"Origin": LISTED})

    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


def test_an_error_answer_still_gets_cors_headers_for_a_listed_origin():
    client = _client(_app([LISTED], []))

    listed = client.get("/fails", headers={"Origin": LISTED})
    unlisted = client.get("/fails", headers={"Origin": UNLISTED})

    assert listed.status_code == 500
    assert listed.headers["access-control-allow-origin"] == LISTED
    assert unlisted.status_code == 500
    assert "access-control-allow-origin" not in unlisted.headers


def test_the_proxy_headers_are_read_before_cors_and_cors_sees_error_answers():
    """Outermost first: the client's address is known also for a preflight
    CORS answers itself, and error answers pass through CORS."""
    from starlette.middleware.cors import CORSMiddleware
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    from sindit.api.errors import _ErrorAnswers
    from sindit.api.network_access import VaryOnWorkspace

    app = _app([LISTED], [PROXY])

    assert [m.cls for m in app.user_middleware] == [
        ProxyHeadersMiddleware,
        VaryOnWorkspace,
        CORSMiddleware,
        _ErrorAnswers,
    ]


def test_origins_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv(CORS_ALLOWED_ORIGINS, f" {LISTED}/ , http://localhost:5173")
    monkeypatch.delenv(TRUSTED_PROXIES, raising=False)
    app = FastAPI()
    install_from_environment(app)

    @app.get("/peer")
    def peer():
        return {}

    client = _client(app)
    for origin in (LISTED, "http://localhost:5173"):
        response = client.get("/peer", headers={"Origin": origin})
        assert response.headers["access-control-allow-origin"] == origin
    response = client.get("/peer", headers={"Origin": UNLISTED})
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize(
    "value, origins",
    [
        (None, []),
        ("", []),
        (" , ", []),
        ("HTTPS://Frontend.Example/", ["https://frontend.example"]),
        ("https://frontend.example:443", ["https://frontend.example"]),
        ("http://frontend.example:80", ["http://frontend.example"]),
        ("http://localhost:5173", ["http://localhost:5173"]),
        ("https://[::1]:8443", ["https://[::1]:8443"]),
        (f"{LISTED},{LISTED}/", [LISTED]),
        ("https://[2001:0DB8:0:0::1]", ["https://[2001:db8::1]"]),
        ("https://xn--bcher-kva.example", ["https://xn--bcher-kva.example"]),
        # The final dot is kept: browsers send it, and it is another origin.
        (f"{LISTED}., {LISTED}", [f"{LISTED}.", LISTED]),
    ],
)
def test_allowed_origins_are_written_as_a_browser_sends_them(value, origins):
    assert parse_allowed_origins(value) == origins


@pytest.mark.parametrize(
    "entry",
    [
        "*",
        "https://*.example",
        "frontend.example",
        "ftp://frontend.example",
        "https://frontend.example/app",
        "https://frontend.example?x=1",
        "https://frontend.example#top",
        "https://user@frontend.example",
        "https://frontend.example:port",
        "https://",
        "https://front end.example",
        "https://[v1.frontend.example]",
        "https://[fe80::1%25eth0]",
        "https://[::1",
        "https://bücher.example",
        "https://frontend..example",
    ],
)
def test_an_entry_that_is_not_an_origin_stops_the_start(entry):
    with pytest.raises(InvalidNetworkSetting) as raised:
        parse_allowed_origins(f"{LISTED}, {entry}")

    assert CORS_ALLOWED_ORIGINS in str(raised.value)
    assert "entry 2" in str(raised.value)


# --- Trusted proxies ----------------------------------------------------------


def test_forwarded_headers_from_an_untrusted_client_are_ignored():
    client = _client(_app([], [PROXY]), peer=CLIENT)

    response = client.get(
        "/peer",
        headers={"X-Forwarded-For": "198.51.100.1", "X-Forwarded-Proto": "https"},
    )

    assert response.json() == {"host": CLIENT, "scheme": "http"}


def test_forwarded_headers_from_a_trusted_proxy_are_used():
    client = _client(_app([], [PROXY]), peer=PROXY)

    response = client.get(
        "/peer",
        headers={"X-Forwarded-For": CLIENT, "X-Forwarded-Proto": "https"},
    )

    assert response.json() == {"host": CLIENT, "scheme": "https"}


def test_a_trusted_network_covers_its_addresses():
    client = _client(_app([], ["10.0.0.0/24"]), peer="10.0.0.200")

    response = client.get("/peer", headers={"X-Forwarded-For": CLIENT})

    assert response.json()["host"] == CLIENT


@pytest.mark.parametrize("peer", ["127.0.0.1", "10.0.0.1", CLIENT])
def test_no_peer_is_trusted_by_default(monkeypatch, peer):
    monkeypatch.delenv(CORS_ALLOWED_ORIGINS, raising=False)
    monkeypatch.delenv(TRUSTED_PROXIES, raising=False)
    app = FastAPI()
    install_from_environment(app)

    @app.get("/peer")
    def where(request: Request):
        return {"host": request.client.host, "scheme": request.url.scheme}

    response = _client(app, peer=peer).get(
        "/peer",
        headers={"X-Forwarded-For": "198.51.100.1", "X-Forwarded-Proto": "https"},
    )

    assert response.json() == {"host": peer, "scheme": "http"}


def test_trusted_proxies_are_read_from_the_environment(monkeypatch):
    monkeypatch.delenv(CORS_ALLOWED_ORIGINS, raising=False)
    monkeypatch.setenv(TRUSTED_PROXIES, f"{PROXY}, fd00::/8")
    app = FastAPI()
    install_from_environment(app)

    @app.get("/peer")
    def where(request: Request):
        return {"host": request.client.host}

    forwarded = {"X-Forwarded-For": CLIENT}
    assert _client(app, peer=PROXY).get("/peer", headers=forwarded).json() == {
        "host": CLIENT
    }
    assert _client(app, peer="fd00::5").get("/peer", headers=forwarded).json() == {
        "host": CLIENT
    }
    assert _client(app, peer="10.0.0.2").get("/peer", headers=forwarded).json() == {
        "host": "10.0.0.2"
    }


@pytest.mark.parametrize(
    "value, proxies",
    [
        (None, []),
        ("", []),
        ("127.0.0.1, ::1", ["127.0.0.1", "::1"]),
        ("172.18.0.0/16", ["172.18.0.0/16"]),
        ("10.0.0.1,10.0.0.1", ["10.0.0.1"]),
    ],
)
def test_trusted_proxies_are_addresses_or_networks(value, proxies):
    assert parse_trusted_proxies(value) == proxies


@pytest.mark.parametrize(
    "entry", ["*", "traefik", "10.0.0.1/33", "10.0.0.1/24", "10.0.0.300"]
)
def test_a_proxy_entry_that_is_not_an_address_stops_the_start(entry):
    with pytest.raises(InvalidNetworkSetting) as raised:
        parse_trusted_proxies(f"{PROXY}, {entry}")

    assert TRUSTED_PROXIES in str(raised.value)
    assert "entry 2" in str(raised.value)


def test_run_sindit_leaves_uvicorns_own_proxy_headers_off():
    """uvicorn would also read the headers from FORWARDED_ALLOW_IPS (default
    127.0.0.1), outside TRUSTED_PROXIES. The server's settings are given to
    ``uvicorn.Config`` (``uvicorn.run`` before B11.2)."""
    tree = ast.parse(RUN_SINDIT.read_text())
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("run", "Config")
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "uvicorn"
    ]

    assert len(calls) == 1
    keywords = {k.arg: k.value for k in calls[0].keywords}
    assert isinstance(keywords.get("proxy_headers"), ast.Constant)
    assert keywords["proxy_headers"].value is False


# --- Shipped setup --------------------------------------------------------------


@pytest.mark.parametrize("variable", [CORS_ALLOWED_ORIGINS, TRUSTED_PROXIES])
def test_compose_takes_the_settings_from_the_operator_empty_by_default(variable):
    compose = yaml.safe_load((REPO / "docker-compose.yaml").read_text())
    environment = compose["services"]["sindit"]["environment"]
    docker_env = dotenv_values(ENV_DIR / "docker_environment_backend.env")
    dev_env = dotenv_values(ENV_DIR / "dev_environment_backend.env")

    assert environment[variable] == f"${{{variable}:-}}"
    assert variable not in docker_env  # the Compose value is the only one
    assert dev_env[variable] == ""
