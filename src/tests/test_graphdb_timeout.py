"""GraphDB queries and updates wait at most the configured timeout (BE-25).

GraphDB is a local socket that stops answering: before the response, or
after its headers."""

import runpy
import socket
import threading

import pytest
import requests

import sindit.util.client_api as client_api
from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
    DEFAULT_GRAPHDB_TIMEOUT,
    GraphDBPersistenceService,
    GraphDBQueryError,
    GraphDBTimeoutError,
)

QUERY = "SELECT * WHERE { ?s ?p ?o } LIMIT 1"
UPDATE = "INSERT DATA { <http://example.org/s> <http://example.org/p> 'o' }"
# Sent before the server stalls: headers announcing a body it never sends.
HEADERS_ONLY = (
    b"HTTP/1.1 200 OK\r\nContent-Type: text/csv\r\nContent-Length: 100\r\n\r\ns\n"
)


@pytest.fixture(params=[b"", HEADERS_ONLY], ids=["no-answer", "headers-only"])
def stalling_graphdb(request):
    """(host, port, requests received) of a server that reads each request,
    sends ``request.param`` and then nothing more."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    received, open_connections = [], []

    def serve():
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return  # closed
            open_connections.append(connection)
            received.append(connection.recv(65536))
            connection.sendall(request.param)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield (*server.getsockname(), received)
    finally:
        server.close()
        for connection in open_connections:
            connection.close()


def _service(monkeypatch, host, port, **kwargs):
    monkeypatch.setattr(GraphDBPersistenceService, "_connect", lambda self: None)
    return GraphDBPersistenceService(host, str(port), "sindit", **kwargs)


@pytest.mark.parametrize(
    "call",
    [lambda s: s.graph_query(QUERY, "text/csv"), lambda s: s.graph_update(UPDATE)],
)
def test_a_call_past_the_timeout_raises_once(monkeypatch, stalling_graphdb, call):
    """A GraphDB that stops answering raises a timeout error after the
    configured time; the call is not sent again (an update may have
    landed)."""
    host, port, received = stalling_graphdb
    service = _service(monkeypatch, host, port, timeout=0.2)

    with pytest.raises(GraphDBTimeoutError, match="0.2 s") as raised:
        call(service)

    assert isinstance(raised.value, GraphDBQueryError)
    assert len(received) == 1


def test_the_timeout_defaults_and_must_be_positive(monkeypatch):
    sent = []

    def answering_post(*args, **kwargs):
        sent.append(kwargs["timeout"])
        response = requests.Response()
        response.status_code = 200
        response._content = b"s\n"
        return response

    monkeypatch.setattr(client_api.requests, "post", answering_post)
    _service(monkeypatch, "graphdb.invalid", 7200).graph_query(QUERY, "text/csv")
    assert sent == [DEFAULT_GRAPHDB_TIMEOUT]
    for timeout in (0, -1, float("nan")):
        with pytest.raises(ValueError):
            _service(monkeypatch, "graphdb.invalid", 7200, timeout=timeout)


def test_graphdb_timeout_is_read_from_the_environment(monkeypatch):
    monkeypatch.setattr(GraphDBPersistenceService, "_connect", lambda self: None)
    for name, value in {
        "GRAPHDB_HOST": "graphdb.invalid",
        "GRAPHDB_PORT": "7200",
        "GRPAPHDB_REPOSITORY": "sindit",
        "GRAPHDB_USERNAME": "",
        "GRAPHDB_PASSWORD": "",
        "GRAPHDB_TIMEOUT": "7.5",
    }.items():
        monkeypatch.setenv(name, value)

    # Run without registering the module: other tests replace it.
    module = runpy.run_module("sindit.initialize_kg_connectors")

    assert module["kg_service"]._GraphDBPersistenceService__timeout == 7.5


def test_client_api_requests_have_a_default_timeout(monkeypatch):
    """Requests without an explicit timeout no longer wait forever."""
    sent = []
    for method in ("post", "put", "patch", "delete"):
        monkeypatch.setattr(
            client_api.requests,
            method,
            lambda *a, m=method, **k: sent.append((m, k["timeout"])),
        )
    api = client_api.ClientAPI("http://api.invalid")
    api.post("/x", retries=0)
    api.put("/x", retries=0)
    api.patch("/x", retries=0)
    api.delete("/x", retries=0)
    api.post("/x", retries=0, timeout=3)

    assert sent == [
        ("post", client_api.DEFAULT_TIMEOUT),
        ("put", client_api.DEFAULT_TIMEOUT),
        ("patch", client_api.DEFAULT_TIMEOUT),
        ("delete", client_api.DEFAULT_TIMEOUT),
        ("post", 3),
    ]
