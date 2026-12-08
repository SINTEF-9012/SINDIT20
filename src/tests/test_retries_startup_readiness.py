"""Retries, startup and readiness (B4.3: BE-26, BE-76, BE-77, BE-78).

- BE-26: ``ClientAPI`` slept after its last attempt and returned ``None``;
  GraphDB reads passed it on and writes failed on ``.ok`` (a 500 after a
  minute). Now it raises the last request error, sleeping only between
  attempts, and GraphDB calls raise ``GraphDBQueryError`` (503).
- BE-76: startup retried GraphDB every 10 s for ever, also on 401/403/404.
  Now those stop startup at once, other failures after a capped number of
  attempts, and importing the API connects to nothing.
- BE-77: ``/health/ready`` was 204 also without GraphDB.
- BE-78: ``graphdb_reload.sh`` exited 0 when GraphDB rejected an upload.

No service is needed: GraphDB is a stand-in, the reload script runs against
a stand-in ``curl``.
"""

import os
import runpy
import socket
import ssl
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient
from requests.auth import _basic_auth_str

import tests.test_workspace_isolation as isolation
from sindit.api.errors import KG_UNAVAILABLE, api_error
from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
    CONNECT_ATTEMPTS,
    READY_TIMEOUT,
    GraphDBConfigurationError,
    GraphDBPersistenceService,
    GraphDBQueryError,
    GraphDBUnavailableError,
)
from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
    _RegisteringAdapter,
)
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util import client_api

REPO = Path(__file__).resolve().parents[2]
api = isolation.api


def _answer(status: int, body: bytes = b"") -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = body
    response._content_consumed = True  # iter_content reads ``_content``
    return response


@pytest.fixture
def sleeps(monkeypatch):
    """The sleeps of the retry loops, recorded instead of slept."""
    slept = []
    monkeypatch.setattr(client_api.time, "sleep", slept.append)
    return slept


# ------------------------------------------------------------------ BE-26

CALLS = {
    "get_json": "get",
    "get_raw": "get",
    "get_str": "get",
    "get_int": "get",
    "get_float": "get",
    "post": "post",
    "put": "put",
    "patch": "patch",
    "delete": "delete",
}


@pytest.mark.parametrize("method, verb", CALLS.items())
def test_a_request_that_keeps_failing_raises_after_its_retries(
    monkeypatch, sleeps, method, verb
):
    """``retries=3``: four attempts, three sleeps (none after the last),
    then the last error; never ``None``."""
    attempts = []

    def refused(*args, **kwargs):
        attempts.append(args)
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(client_api.requests, verb, refused)
    api_client = client_api.ClientAPI("http://service.invalid")

    with pytest.raises(requests.ConnectionError):
        getattr(api_client, method)("/x", retries=3)

    assert len(attempts) == 4
    assert sleeps == [1, 2, 4]


def test_no_retries_means_one_attempt_and_no_sleep(monkeypatch, sleeps):
    def refused(*args, **kwargs):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(client_api.requests, "post", refused)
    with pytest.raises(requests.ConnectionError):
        client_api.ClientAPI("http://service.invalid").post("/x", retries=0)
    assert sleeps == []


def test_a_request_that_succeeds_on_a_retry_returns_its_answer(monkeypatch, sleeps):
    answers = [requests.ConnectionError("refused"), _answer(200, b"7")]

    def flaky(*args, **kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(client_api.requests, "get", flaky)
    assert client_api.ClientAPI("http://service.invalid").get_int("/x", retries=5) == 7
    assert sleeps == [1]


def test_get_json_retries_a_body_that_is_not_json(monkeypatch, sleeps):
    """As before: a malformed answer is retried like a failed request."""
    answers = [_answer(200, b"<html>busy</html>"), _answer(200, b'{"a": 1}')]
    monkeypatch.setattr(client_api.requests, "get", lambda *a, **k: answers.pop(0))

    api_client = client_api.ClientAPI("http://service.invalid")
    assert api_client.get_json("/x", retries=2) == {"a": 1}
    assert sleeps == [1]


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.graph_query("ASK {}", "text/csv"),
        lambda s: s.graph_update("INSERT DATA {}"),
    ],
    ids=["query", "update"],
)
def test_an_unreachable_graphdb_raises_a_query_error(monkeypatch, sleeps, call):
    """Six attempts, five sleeps (31 s, not 63 s), then ``GraphDBQueryError``
    (503 for a route) without the request error's text, which quotes the
    URL."""
    attempts = []

    def refused(url, **kwargs):
        attempts.append(url)
        raise requests.ConnectionError(f"cannot reach {url}")

    monkeypatch.setattr(client_api.requests, "post", refused)
    service = GraphDBPersistenceService("graphdb.invalid", "7200", "sindit")

    with pytest.raises(GraphDBQueryError) as raised:
        call(service)

    assert len(attempts) == 6
    assert sleeps == [1, 2, 4, 8, 16]
    assert "graphdb.invalid" not in str(raised.value)
    assert api_error(raised.value, "testing").status_code == 503


# ------------------------------------------------------------------ BE-76


@pytest.fixture
def health(monkeypatch):
    """Health check answers for ``connect``, in order (an exception is
    raised); records the requests and sleeps."""
    state = type("Health", (), {})()
    state.answers, state.requests, state.sleeps = [], [], []

    def get(url, **kwargs):
        state.requests.append((url, kwargs))
        answer = state.answers.pop(0) if len(state.answers) > 1 else state.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    module = sys.modules[GraphDBPersistenceService.__module__]
    monkeypatch.setattr(module.requests, "get", get)
    monkeypatch.setattr(module.time, "sleep", state.sleeps.append)
    return state


def test_the_service_connects_to_nothing_when_made(health):
    health.answers = [AssertionError("no request expected")]
    service = GraphDBPersistenceService("graphdb.invalid", "7200", "sindit")
    assert health.requests == []
    assert service.is_connected() is False


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_permanent_configuration_error_stops_at_once(health, status):
    """Wrong credentials or repository: one request, no retry."""
    health.answers = [_answer(status, b"repository-detail")]
    service = GraphDBPersistenceService("graphdb.invalid", "7200", "sindit")

    with pytest.raises(GraphDBConfigurationError) as raised:
        service.connect()

    assert len(health.requests) == 1
    assert health.sleeps == []
    assert f"HTTP {status}" in str(raised.value)
    assert "repository-detail" not in str(raised.value)


@pytest.mark.parametrize(
    "failure", [requests.ConnectionError("refused"), _answer(503)], ids=str
)
def test_an_unreachable_graphdb_stops_startup_after_the_allowed_attempts(
    health, failure
):
    health.answers = [failure]
    service = GraphDBPersistenceService("graphdb.invalid", "7200", "sindit")

    with pytest.raises(GraphDBUnavailableError):
        service.connect(attempts=4, retry_delay=10)

    assert len(health.requests) == 4
    assert health.sleeps == [10, 10, 10]
    assert service.is_connected() is False


def test_startup_waits_for_a_graphdb_that_comes_up(health):
    health.answers = [requests.ConnectionError("refused"), _answer(503), _answer(200)]
    service = GraphDBPersistenceService("graphdb.invalid", "7200", "sindit")

    service.connect()

    assert len(health.requests) == 3
    assert (
        health.requests[0][0]
        == "http://graphdb.invalid:7200/repositories/sindit/health"
    )
    assert service.is_connected() is True
    assert CONNECT_ATTEMPTS * 10 >= 60  # the default waits minutes, not seconds


def _initialize_kg_connectors(monkeypatch):
    for name, value in {
        "GRAPHDB_HOST": "graphdb.invalid",
        "GRAPHDB_PORT": "7200",
        "GRPAPHDB_REPOSITORY": "sindit",
        "GRAPHDB_USERNAME": "",
        "GRAPHDB_PASSWORD": "",
    }.items():
        monkeypatch.setenv(name, value)
    # Run without registering the module: other tests replace it.
    return runpy.run_module("sindit.initialize_kg_connectors")


@pytest.mark.parametrize(
    "error",
    [GraphDBConfigurationError("HTTP 401"), GraphDBUnavailableError("no answer")],
)
def test_startup_exits_when_graphdb_cannot_be_used(monkeypatch, error):
    module = _initialize_kg_connectors(monkeypatch)

    class Refusing:
        def connect(self):
            raise error

    with pytest.raises(SystemExit) as exited:
        module["connect_at_startup"](Refusing())
    assert exited.value.code == 1


def test_startup_goes_on_once_graphdb_answers(monkeypatch):
    module = _initialize_kg_connectors(monkeypatch)
    connected = []

    class Answering:
        def connect(self):
            connected.append(True)

    module["connect_at_startup"](Answering())
    assert connected == [True]


def test_run_sindit_connects_before_it_imports_the_api():
    source = (REPO / "src/sindit/run_sindit.py").read_text()
    assert source.index("connect_at_startup()") < source.index("from sindit.api")


def test_the_api_imports_without_graphdb(tmp_path):
    """Importing every API module sends no request to GraphDB (it used to
    wait for it for ever). Run in a fresh interpreter: the other tests
    replace these modules."""
    code = textwrap.dedent(
        """
        import requests

        sent = []
        def record(method):
            def send(url, *args, **kwargs):
                sent.append((method, url))
                raise requests.ConnectionError("no network in this test")
            return send
        for method in ("get", "post", "put", "patch", "delete", "request"):
            setattr(requests, method, record(method))

        from sindit.api import (  # noqa: F401
            ai_deployment_endpoints, ai_inference_endpoints,
            authentication_endpoints, connection_endpoints, dataspace_endpoints,
            health_endpoints, kg_endpoints, kg_relationship_endpoints,
            metamodel_endpoints, vault_endpoints, workspace_endpoints,
        )
        assert sent == [], sent
        print("imported")
        """
    )
    env = {
        **os.environ,
        "GRAPHDB_HOST": "graphdb.invalid",
        "GRAPHDB_PORT": "7200",
        "GRPAPHDB_REPOSITORY": "sindit",
        "GRAPHDB_USERNAME": "",
        "GRAPHDB_PASSWORD": "",
        "USE_KEYCLOAK": "False",
        "USE_HASHICORP_VAULT": "False",
        "SECRET_KEY": "0" * 64,
        "USER_PATH": str(tmp_path / "user.json"),
        "WORKSPACE_PATH": str(tmp_path / "workspace.json"),
        "FSVAULT_PATH": str(tmp_path / "vault.properties"),
    }
    (tmp_path / "user.json").write_text("{}")
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO / "src/sindit",
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "imported" in result.stdout


# ------------------------------------------------------------------ BE-77


def test_readiness_is_503_while_graphdb_does_not_answer(api, monkeypatch):
    from sindit.api import health_endpoints  # noqa: F401  (registers the routes)

    ready = [False]
    monkeypatch.setattr(api.kg_service, "is_ready", lambda: ready[0], raising=False)
    client = TestClient(api.app)

    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {"detail": KG_UNAVAILABLE}
    assert client.get("/health/live").status_code == 204

    ready[0] = True
    assert client.get("/health/ready").status_code == 204


TRUE = b'{"head": {}, "boolean": true}'


def _http(status: str, body: bytes, content_type=b"application/sparql-results+json"):
    return (
        b"HTTP/1.1 "
        + status.encode()
        + b"\r\nContent-Type: "
        + content_type
        + b"\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body)
        + body
    )


class StandInGraphDB:
    """A local server that answers each connection with the next of
    ``answers``: bytes to send (then close), or a callable that gets the
    connection and a stop event. Records the requests."""

    def __init__(self, *answers, tls=None):
        self.tls = tls
        self.answers = list(answers)
        self.requests = []
        self.stop = threading.Event()
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(8)
        self.host, self.port = self.server.getsockname()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while not self.stop.is_set():
            try:
                connection, _ = self.server.accept()
            except OSError:
                return  # closed
            if self.tls is not None:
                try:
                    connection = self.tls.wrap_socket(connection, server_side=True)
                except OSError:
                    connection.close()
                    continue
            with connection:
                self.requests.append(self._read_request(connection))
                answer = (
                    self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
                )
                try:
                    if callable(answer):
                        answer(connection, self.stop)
                    else:
                        connection.sendall(answer)
                except OSError:
                    pass  # the probe closed the connection

    @staticmethod
    def _read_request(connection) -> bytes:
        """The request's head and its ``Content-Length`` body."""
        request = b""
        while b"\r\n\r\n" not in request:
            data = connection.recv(65536)
            if not data:
                return request
            request += data
        head = request.split(b"\r\n\r\n", 1)[0].lower()
        length = 0
        for line in head.split(b"\r\n"):
            if line.startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        while len(request.split(b"\r\n\r\n", 1)[1]) < length:
            data = connection.recv(65536)
            if not data:
                break
            request += data
        return request

    def close(self):
        self.stop.set()
        self.server.close()


def _probes():
    return [t for t in threading.enumerate() if t.name == "graphdb-ready"]


def _no_probe_left():
    for probe in _probes():
        probe.join(timeout=0.3)
    return _probes() == []


def _silent(connection, stop):
    stop.wait(10)


@pytest.mark.parametrize(
    "answer, ready",
    [
        (_silent, False),
        (_http("500 Internal Server Error", b""), False),
        (_http("401 Unauthorized", b""), False),
        (_http("200 OK", b"<html><body>Log in</body></html>", b"text/html"), False),
        (_http("204 No Content", b""), False),
        (_http("302 Found", b""), False),
        (_http("200 OK", b'{"head": {}, "boolean": false}'), False),
        (_http("200 OK", b"[true]"), False),
        (_http("200 OK", b'{"boolean": true' + b" " * 5000 + b"}"), False),
        (_http("200 OK", b"[" * 4000), False),
        (_http("200 OK", TRUE), True),
    ],
    ids=[
        "no-answer",
        "http-500",
        "http-401",
        "html-page",
        "empty-204",
        "redirect",
        "false",
        "not-an-object",
        "too-long",
        "too-deep",
        "answered",
    ],
)
def test_graphdb_is_ready_when_it_answers_a_trivial_query(answer, ready):
    graphdb = StandInGraphDB(answer)
    service = GraphDBPersistenceService(
        graphdb.host, str(graphdb.port), "sindit", "reader", "made-up"
    )
    try:
        started = time.monotonic()
        assert SINDITKGConnector(service).is_ready() is ready
        assert time.monotonic() - started < READY_TIMEOUT + 0.5
    finally:
        graphdb.close()

    assert len(graphdb.requests) == 1  # one attempt, no retries
    request = graphdb.requests[0]
    assert request.startswith(b"POST /repositories/sindit HTTP/1.1\r\n")
    assert b"query=ASK+%7B%7D" in request
    assert b"Authorization: Basic cmVhZGVyOm1hZGUtdXA=" in request
    assert _no_probe_left()


def test_an_unreachable_graphdb_is_not_ready():
    unused = socket.socket()
    unused.bind(("127.0.0.1", 0))
    port = unused.getsockname()[1]
    unused.close()
    service = GraphDBPersistenceService("127.0.0.1", str(port), "sindit")
    assert service.is_ready(timeout=0.5) is False


def test_readiness_sends_the_credentials_as_every_graphdb_request_does():
    """Basic auth as ``requests`` encodes it (Latin-1), also for a password
    that is not ASCII."""
    graphdb = StandInGraphDB(_http("200 OK", TRUE))
    service = GraphDBPersistenceService(
        graphdb.host, str(graphdb.port), "sindit", "reader", "passé"
    )
    try:
        assert service.is_ready() is True
    finally:
        graphdb.close()
    expected = _basic_auth_str("reader", "passé").encode()
    assert b"Authorization: " + expected in graphdb.requests[0]


def test_readiness_goes_through_the_proxy_from_the_environment(monkeypatch):
    """As every GraphDB request does (``requests`` reads the proxy, and the
    CA bundle, from the environment)."""
    proxy = StandInGraphDB(_http("200 OK", TRUE))
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, f"http://{proxy.host}:{proxy.port}")
    service = GraphDBPersistenceService("graphdb.invalid", "7200", "sindit")
    try:
        assert service.is_ready() is True
    finally:
        proxy.close()
    assert proxy.requests[0].startswith(
        b"POST http://graphdb.invalid:7200/repositories/sindit HTTP/1.1\r\n"
    )


def test_readiness_ends_while_a_proxy_trickles_its_tunnel_answer(monkeypatch):
    """HTTPS through a proxy: the proxy's answer to ``CONNECT`` is read
    while connecting; a trickled one ends at the deadline too."""
    proxy = StandInGraphDB(
        _trickle(b"HTTP/1.1 200 Connection established\r\nX-Slow: ", b"a")
    )
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, f"http://{proxy.host}:{proxy.port}")
    service = GraphDBPersistenceService("https://graphdb.invalid", "7200", "sindit")
    try:
        started = time.monotonic()
        assert service.is_ready(timeout=0.5) is False
        assert time.monotonic() - started < 0.8
        assert _no_probe_left()
    finally:
        proxy.close()
    assert proxy.requests[0].startswith(b"CONNECT graphdb.invalid:7200 HTTP/")


def test_the_probe_adapter_registers_the_sockets_a_session_opens():
    """Through ``Session.send``, as the probe sends: whichever hook this
    requests version asks for its pool, the socket is registered. The
    adapter covers every version's hook."""
    graphdb = StandInGraphDB(_http("200 OK", TRUE))
    registered = []
    url = f"http://{graphdb.host}:{graphdb.port}/repositories/sindit"
    try:
        with requests.Session() as session:
            session.mount("http://", _RegisteringAdapter(registered.append))
            assert session.post(url, data={"query": "ASK {}"}).status_code == 200
    finally:
        graphdb.close()
    assert len(registered) == 1 and isinstance(registered[0], socket.socket)
    for hook in (
        "get_connection",
        "_get_connection",
        "get_connection_with_tls_context",
    ):
        assert hook in vars(_RegisteringAdapter)


def _tls_files(tmp_path):
    """A self-signed certificate for 127.0.0.1 and its key (files)."""
    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    import datetime
    import ipaddress

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "stand-in")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_file, key_file


def test_readiness_ends_while_graphdb_trickles_headers_over_tls(tmp_path, monkeypatch):
    """Direct HTTPS: TLS wrapping detaches the socket the probe registered;
    the probe still ends at the deadline, and the next check is ready (the
    CA bundle from the environment is used, as for every GraphDB request)."""
    cert_file, key_file = _tls_files(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    graphdb = StandInGraphDB(
        _trickle(b"HTTP/1.1 200 OK\r\nX-Slow: ", b"a"), _healthy, tls=context
    )
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(cert_file))
    service = GraphDBPersistenceService(
        f"https://{graphdb.host}", str(graphdb.port), "sindit"
    )
    try:
        started = time.monotonic()
        assert service.is_ready(timeout=1) is False
        assert time.monotonic() - started < 1.3
        assert _no_probe_left()

        assert service.is_ready(timeout=2) is True
    finally:
        graphdb.close()


def _healthy(connection, stop):
    connection.sendall(_http("200 OK", TRUE))


def _trickle(head: bytes, each: bytes):
    def answer(connection, stop):
        connection.sendall(head)
        while not stop.wait(0.05):
            connection.sendall(each)

    return answer


TRICKLES = {
    "header": _trickle(b"HTTP/1.1 200 OK\r\nX-Slow: ", b"a"),
    "content-length": _trickle(
        b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n", b" "
    ),
    "connection-close": _trickle(
        b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\nConnection: close\r\n\r\n",
        b" ",
    ),
    "chunked": _trickle(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n", b"1\r\n \r\n"
    ),
}


@pytest.mark.parametrize("trickle", TRICKLES.values(), ids=TRICKLES.keys())
def test_readiness_ends_at_its_deadline_while_graphdb_trickles(trickle):
    """A GraphDB (or proxy) that sends a byte now and then, in the headers
    or the body, never finishing, does not hold the readiness check past its
    deadline; its probe ends at the deadline too, and the next check,
    answered normally, is ready."""
    graphdb = StandInGraphDB(trickle, _healthy)
    service = GraphDBPersistenceService(graphdb.host, str(graphdb.port), "sindit")
    try:
        started = time.monotonic()
        assert service.is_ready(timeout=0.5) is False
        assert time.monotonic() - started < 0.8
        assert _no_probe_left()

        assert service.is_ready(timeout=2) is True
    finally:
        graphdb.close()


# ------------------------------------------------------------------ BE-78

FAKE_CURL = r"""#!/bin/bash
# Stands in for curl: records its call and answers by the uploaded file's
# name: rejected-*.ttl HTTP 400, redirect-*.ttl HTTP 302 (curl does not
# follow it; --fail would not fail on it), unreachable-*.ttl no answer
# (exit 7, status 000), anything else HTTP 204. Without --write-out it
# behaves like curl without --fail: exit 0 for any HTTP answer.
echo "$*" >> "$CURL_CALLS"
output=/dev/stdout
format=""
code=204
while [[ $# -gt 0 ]]; do
  case "$1" in
    --output|-o) output=$2; shift ;;
    --write-out|-w) format=$2; shift ;;
    @*rejected-*) code=400 ;;
    @*redirect-*) code=302 ;;
    @*unreachable-*) code=000 ;;
  esac
  shift
done
[[ $code == 400 ]] && echo "MALFORMED QUERY: rejected" > "$output"
[[ -n $format ]] && printf '%s' "${format//%\{http_code\}/$code}"
[[ $code == 000 ]] && exit 7
exit 0
"""


def _reload(tmp_path, *files):
    model = tmp_path / "graph_model"
    model.mkdir()
    for name in files:
        (model / name).write_text("<urn:a> <urn:b> <urn:c> .\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)
    calls = tmp_path / "calls"
    calls.write_text("")
    result = subprocess.run(
        ["bash", str(REPO / "GraphDB/graphdb_reload.sh")],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CURL_CALLS": str(calls),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, calls.read_text().splitlines()


@pytest.mark.parametrize(
    "refused", ["rejected-b.ttl", "redirect-b.ttl", "unreachable-b.ttl"]
)
def test_the_reload_script_fails_when_an_upload_is_not_accepted(tmp_path, refused):
    """Every file is still tried; one not accepted (an error, a redirect or
    no answer), also not the last, makes the script exit non-zero."""
    result, calls = _reload(tmp_path, "a.ttl", refused, "c.ttl")

    assert result.returncode != 0
    assert len(calls) == 3
    assert refused in result.stderr
    assert "a.ttl" not in result.stderr and "c.ttl" not in result.stderr
    assert "MALFORMED" not in result.stderr + result.stdout  # GraphDB's answer


def test_the_reload_script_succeeds_when_every_upload_is_accepted(tmp_path):
    result, calls = _reload(tmp_path, "a.ttl", "b.ttl")

    assert result.returncode == 0, result.stderr
    assert len(calls) == 2
    assert all(call.endswith("/repositories/SINDIT/statements") for call in calls)
