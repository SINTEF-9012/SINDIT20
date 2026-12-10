"""Outbound destinations a user configures follow one policy (B5.3: BE-69,
decision 7).

Before, any active user could point an AI deployment's ``endpointUrl``, a
dataspace's EDC ``endpoint`` or a connection's host at any address the
backend reaches: GraphDB, the vault, a cloud metadata service. The AI
endpoint's answer is stored and returned, and its POST followed redirects.
Now a destination must be a public address unless OUTBOUND_ALLOWED_NETWORKS
lists its network or its host name; a host is checked on every address it
resolves to, and the client connects to a checked address. A refused
destination answers 422 on the create routes and starts no runtime.

Hosts are resolved by a stand-in (``outbound._getaddrinfo``), so no lookup
leaves the machine; connections are recorded instead of made, except to a
local HTTP server for the redirect tests.
"""

import importlib
import ipaddress
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import boto3
import botocore.endpoint
import pytest
import requests
import yaml
from dotenv import dotenv_values
from influxdb_client import InfluxDBClient

from sindit.ai_inference.ai_model_invoker import AIModelInvoker
from sindit.connectors import (
    connector_influxdb,
    connector_mqtt,
    connector_postgresql,
    connector_s3,
)
from sindit.dataspace.edc_client import EDCManagementClient
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.util import outbound
from sindit.util.outbound import (
    OUTBOUND_ALLOWED_NETWORKS,
    DestinationRefused,
    InvalidOutboundSetting,
    OutboundPolicy,
)

from .test_dataspace_endpoints import (  # noqa: F401
    FakeEDC,
    _auth,
    _dataspace_body,
    api,
    fresh,
)

REAL_CHECK = outbound.checked_addresses
REPO = Path(__file__).resolve().parents[2]
ENV_DIR = REPO / "src" / "sindit" / "environment_and_configuration"
EX = "http://example.org/test#"

PRIVATE = "10.0.0.5"
PUBLIC = "8.8.8.8"
# Host names and what they resolve to.
HOSTS = {
    "internal.test": [PRIVATE],
    "public.test": [PUBLIC],
    "mixed.test": [PUBLIC, PRIVATE],
    "metadata.test": ["169.254.169.254"],
    "minio": ["172.18.0.3"],
    "other-name.test": ["172.18.0.3"],
    "local.test": ["127.0.0.1"],
}


def _resolve(host, port, *args, **kwargs):
    try:
        addresses = [str(ipaddress.ip_address(host))]
    except ValueError:
        if host not in HOSTS:
            raise socket.gaierror(socket.EAI_NONAME, "unknown in this test")
        addresses = HOSTS[host]
    port = int(port) if port is not None else 0
    infos = []
    for address in addresses:
        if ipaddress.ip_address(address).version == 6:
            infos.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port)))
        else:
            infos.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)))
    return infos


@pytest.fixture
def policy(monkeypatch):
    """The policy on (conftest turns it off for other tests), with the
    stand-in resolver; ``allow(value)`` sets OUTBOUND_ALLOWED_NETWORKS."""
    monkeypatch.setattr(outbound, "checked_addresses", REAL_CHECK)
    monkeypatch.setattr(outbound, "_getaddrinfo", _resolve)
    monkeypatch.setattr(outbound, "_policy", OutboundPolicy())
    # Straight to the local test server, whatever proxy the shell sets.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)

    def allow(value):
        outbound.set_policy(OutboundPolicy.parse(value))

    return allow


class Recorded(OSError):
    """Raised instead of connecting, after the address was recorded."""


@pytest.fixture
def connects(monkeypatch):
    """The addresses urllib3-based clients connect to; none is made."""
    made = []

    def create_connection(address, *args, **kwargs):
        made.append(address)
        raise Recorded("not connecting in a test")

    monkeypatch.setattr(
        outbound.urllib3_connection, "create_connection", create_connection
    )
    return made


# ------------------------------------------------------------ the setting


def test_an_unset_or_empty_setting_allows_only_public_addresses():
    for value in (None, "", " , "):
        parsed = OutboundPolicy.parse(value)
        assert parsed.networks == () and parsed.names == frozenset()


def test_the_setting_takes_addresses_networks_and_host_names():
    parsed = OutboundPolicy.parse(
        " 10.0.0.0/8, 192.168.1.5 ,fd00::/8, MinIO, edc.local."
    )
    assert [str(n) for n in parsed.networks] == [
        "10.0.0.0/8",
        "192.168.1.5/32",
        "fd00::/8",
    ]
    assert parsed.names == {"minio", "edc.local"}


@pytest.mark.parametrize(
    "value",
    [
        "*",
        "10.0.0.0/8,*",
        "0.0.0.0/0",
        "::/0",
        "10.0.0.1/8",
        "*.example.org",
        "not a host",
        "-bad.example",
        "a..b",
        "http://minio:9000",
        "minio:9000",
        "10.0.0.0/33",
    ],
)
def test_an_unusable_entry_stops_the_start(monkeypatch, value):
    with pytest.raises(InvalidOutboundSetting) as raised:
        OutboundPolicy.parse(value)
    assert OUTBOUND_ALLOWED_NETWORKS in str(raised.value)
    monkeypatch.setenv(OUTBOUND_ALLOWED_NETWORKS, value)
    with pytest.raises(InvalidOutboundSetting):
        outbound.configure_from_environment()


def test_the_api_reads_the_setting_when_it_starts():
    source = (REPO / "src" / "sindit" / "api" / "api.py").read_text()
    assert "\nconfigure_from_environment()\n" in source


def test_compose_and_env_files_pass_the_setting():
    compose = yaml.safe_load((REPO / "docker-compose.yaml").read_text())
    environment = compose["services"]["sindit"]["environment"]
    assert environment[OUTBOUND_ALLOWED_NETWORKS] == "${OUTBOUND_ALLOWED_NETWORKS:-}"
    for name in ("dev_environment_backend.env", "docker_environment_backend.env"):
        values = dotenv_values(ENV_DIR / name)
        if OUTBOUND_ALLOWED_NETWORKS in values:
            OutboundPolicy.parse(values[OUTBOUND_ALLOWED_NETWORKS])
    assert OUTBOUND_ALLOWED_NETWORKS in dotenv_values(
        ENV_DIR / "dev_environment_backend.env"
    )


# ------------------------------------------------------------ addresses


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "::1",
        "0.0.0.0",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.0.1",
        "169.254.169.254",  # cloud metadata (link-local)
        "100.100.100.200",  # cloud metadata (shared address space)
        "fd00:ec2::254",  # cloud metadata (unique-local)
        "fe80::1",
        "224.0.0.1",
        "::ffff:10.0.0.1",  # IPv4-mapped
        "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
        "2002:a9fe:a9fe::1",  # 6to4 of 169.254.169.254
        "192.0.2.1",  # documentation
        "fec0::1",  # IPv6 site-local (deprecated), global to ipaddress
        "5f00::1",  # reserved
    ],
)
def test_a_non_public_address_is_refused_by_default(policy, address):
    with pytest.raises(DestinationRefused) as raised:
        outbound.checked_addresses(address, 80)
    assert address not in str(raised.value)


@pytest.mark.parametrize("address", [PUBLIC, "2001:4860:4860::8888"])
def test_a_public_address_is_allowed(policy, address):
    assert outbound.checked_addresses(address, 80)[0][4][0] == address


def test_a_name_is_checked_on_every_address_it_resolves_to(policy):
    assert outbound.checked_addresses("public.test", 80)[0][4][0] == PUBLIC
    for host in ("internal.test", "mixed.test", "metadata.test"):
        with pytest.raises(DestinationRefused) as raised:
            outbound.checked_addresses(host, 80)
        assert host not in str(raised.value)
        assert "10.0.0.5" not in str(raised.value)


def test_a_listed_network_or_name_is_allowed(policy):
    policy("10.0.0.0/8, minio")
    assert outbound.checked_addresses("internal.test", 80)[0][4][0] == PRIVATE
    assert outbound.checked_addresses("::ffff:10.0.0.9", 80)
    assert outbound.checked_addresses("MinIO.", 80)[0][4][0] == "172.18.0.3"
    # The same address under another name is not listed.
    with pytest.raises(DestinationRefused):
        outbound.checked_addresses("other-name.test", 80)
    with pytest.raises(DestinationRefused):
        outbound.checked_addresses("metadata.test", 80)


@pytest.mark.parametrize(
    "host", [None, "", "/var/run/postgresql", "a.test,b.test", "two words", "é.test"]
)
def test_what_is_no_host_is_refused(policy, host):
    with pytest.raises(DestinationRefused):
        outbound.checked_addresses(host, 80)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://public.test/x",
        "gopher://public.test/",
        "public.test/predict",
        "http:///predict",
        "http://public.test:99999/",
    ],
)
def test_only_http_urls_with_a_host_are_allowed(policy, url):
    with pytest.raises(DestinationRefused):
        outbound.check_url(url)


def test_a_name_that_does_not_resolve_is_left_to_the_connection(policy):
    outbound.check_url("http://unknown.test/predict")
    with pytest.raises(socket.gaierror):
        outbound.checked_addresses("unknown.test", 80)


# ------------------------------------------------------------ MQTT


def _mqtt(host):
    return connector_mqtt.MQTTConnector(host=host, port=1883, uri=EX + "mqtt")


def test_mqtt_refuses_a_private_broker_by_default(policy, monkeypatch):
    connector = _mqtt("internal.test")
    connect = mock.Mock()
    monkeypatch.setattr(connector.client, "connect", connect)

    with pytest.raises(DestinationRefused):
        connector.start()
    connect.assert_not_called()


def test_mqtt_connects_and_reconnects_to_checked_addresses_only(policy, monkeypatch):
    made = []

    def create_connection(address, *args, **kwargs):
        made.append(address)
        return mock.Mock()

    monkeypatch.setattr(connector_mqtt.socket, "create_connection", create_connection)
    client = _mqtt("internal.test").client
    client._host, client._port = "internal.test", 1883

    # paho opens every connection, a reconnect too, here.
    with pytest.raises(DestinationRefused):
        client._create_socket_connection()
    assert made == []

    policy("10.0.0.0/8")
    client._create_socket_connection()
    assert made == [(PRIVATE, 1883)]


# ------------------------------------------------------------ InfluxDB


def test_influxdb_refuses_a_private_server_by_default(policy, monkeypatch):
    built = []
    monkeypatch.setattr(
        connector_influxdb, "InfluxDBClient", lambda **kw: built.append(kw)
    )
    connector = connector_influxdb.InfluxDBConnector(
        host="internal.test", token="made-up-token", uri=EX + "influx"
    )
    with pytest.raises(DestinationRefused):
        connector.start()
    assert built == []


def test_influxdb_connects_to_checked_addresses_only(policy, monkeypatch, connects):
    """The client's own HTTP connections are checked when they are made: a
    name that resolves to a private address by then is refused."""
    client = InfluxDBClient(url="http://internal.test:8086", token="made-up-token")
    connector_influxdb._guard_connections(client)
    pool = client.api_client.rest_client.pool_manager

    with pytest.raises(DestinationRefused):
        pool.request("GET", "http://internal.test:8086/ping", retries=False)
    assert connects == []

    policy("internal.test")
    with pytest.raises(Exception):
        pool.request("GET", "http://internal.test:8086/ping", retries=False)
    assert connects == [(PRIVATE, 8086)]
    client.close()


# ------------------------------------------------------------ PostgreSQL


def _postgresql(host, monkeypatch, calls):
    connection = mock.Mock(closed=False)

    def connect(**kwargs):
        calls.append(kwargs)
        return connection

    monkeypatch.setattr(connector_postgresql.psycopg2, "connect", connect)
    return connector_postgresql.PostgreSQLConnector(
        host=host, port=5432, dbname="plant", uri=EX + "postgresql"
    )


def test_postgresql_refuses_a_private_server_by_default(policy, monkeypatch):
    calls = []
    connector = _postgresql("internal.test", monkeypatch, calls)
    with pytest.raises(DestinationRefused):
        connector.start()
    with pytest.raises(DestinationRefused):
        connector._connect()
    assert calls == []


def test_postgresql_refuses_a_socket_path(policy, monkeypatch):
    calls = []
    policy("10.0.0.0/8, 127.0.0.0/8")
    with pytest.raises(DestinationRefused):
        _postgresql("/var/run/postgresql", monkeypatch, calls)._connect()
    assert calls == []


def test_postgresql_connects_to_the_checked_address(policy, monkeypatch):
    calls = []
    policy("10.0.0.0/8")
    _postgresql("internal.test", monkeypatch, calls)._connect()
    (call,) = calls
    assert call["hostaddr"] == PRIVATE and call["host"] == "internal.test"


# ------------------------------------------------------------ S3


def _s3(host="internal.test"):
    return connector_s3.S3Connector(
        host=host,
        port=9000,
        access_key_id="made-up-id",
        secret_access_key="made-up-key",
        secure=False,
        uri=EX + "s3",
    )


def test_s3_refuses_a_private_endpoint_by_default(policy, monkeypatch):
    built = []
    monkeypatch.setattr(connector_s3.boto3, "client", lambda *a, **kw: built.append(1))
    with pytest.raises(DestinationRefused):
        _s3().start(no_update_connection_status=True)
    assert built == []


def test_s3_connects_to_checked_addresses_only(policy, monkeypatch, connects):
    """Checked again when botocore connects: a name that resolves to a
    private address by then (after the start's check) is refused."""
    answers = iter([[PUBLIC]])

    def changing(host, port, *args, **kwargs):
        if host == "rebinding.test":
            addresses = next(answers, [PRIVATE])
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, int(port)))
                for a in addresses
            ]
        return _resolve(host, port)

    monkeypatch.setattr(outbound, "_getaddrinfo", changing)
    # botocore retries a failed connection; not waiting for it here.
    monkeypatch.setattr(botocore.endpoint.time, "sleep", lambda seconds: None)
    connector = _s3("rebinding.test")
    connector.start(no_update_connection_status=True)
    assert connector.thread is None and connects == []

    policy("internal.test")
    connector = _s3()
    connector.start(no_update_connection_status=True)
    assert connects and connects[0] == (PRIVATE, 9000)


def test_a_real_boto3_client_is_guarded():
    client = boto3.client(
        "s3",
        endpoint_url="http://public.test:9000",
        aws_access_key_id="made-up-id",
        aws_secret_access_key="made-up-key",
        region_name="us-east-1",
    )
    connector_s3._guard_connections(client)
    session = client._endpoint.http_session
    for pool in session._manager.pool_classes_by_scheme.values():
        assert issubclass(pool.ConnectionCls, outbound._CheckedConnect)


# ------------------------------------------------------------ HTTP: AI, EDC


class _Server:
    """A local HTTP server: ``answers`` maps a path to (status, headers,
    body); ``paths`` lists the paths requested."""

    def __init__(self, answers):
        server = self
        self.paths = []

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                server.paths.append(self.path)
                status, headers, body = answers.get(self.path, (404, {}, b""))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value.format(port=server.port))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _answer

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _invoker(url):
    node = AIModelDeployment(uri=EX + "deployment", endpointUrl=url)
    return AIModelInvoker(deployment_node=node, uri=EX + "deployment")


def test_the_ai_endpoint_is_refused_by_default(policy, connects):
    for url in ("http://internal.test/predict", "http://local.test:7200/repositories"):
        with pytest.raises(DestinationRefused):
            _invoker(url).invoke({"x": 1})
        with pytest.raises(DestinationRefused):
            _invoker(url).check_destination()
    with pytest.raises(DestinationRefused):
        _invoker("file:///etc/passwd").invoke({"x": 1})
    assert connects == []


def test_a_public_ai_endpoint_is_called(policy, connects):
    with pytest.raises(requests.ConnectionError):
        _invoker("http://public.test/predict").invoke({"x": 1})
    assert connects == [(PUBLIC, 80)]


def test_an_allowed_ai_endpoint_answers_and_its_redirect_is_not_followed(policy):
    policy("local.test")
    answers = {
        "/predict": (200, {"Content-Type": "application/json"}, b'{"y": 2}'),
        "/moved": (307, {"Location": "http://local.test:{port}/elsewhere"}, b""),
        "/elsewhere": (200, {"Content-Type": "application/json"}, b'{"y": 3}'),
    }
    with _Server(answers) as server:
        base = f"http://local.test:{server.port}"
        assert _invoker(base + "/predict").invoke({"x": 1}) == {"y": 2}
        with pytest.raises(requests.HTTPError):
            _invoker(base + "/moved").invoke({"x": 1})
    assert server.paths == ["/predict", "/moved"]


def test_the_edc_endpoint_is_refused_by_default(policy, connects):
    for endpoint in ("http://internal.test/management", "ftp://public.test/x"):
        with pytest.raises(DestinationRefused):
            EDCManagementClient(endpoint=endpoint)
    assert connects == []


def test_an_allowed_edc_does_not_lead_to_a_refused_destination(policy):
    """A redirect is checked before it is followed, also from an allowed
    EDC: here to the cloud metadata address."""
    policy("local.test")
    answers = {
        "/management/v3/assets/a": (
            302,
            {"Location": "http://169.254.169.254/latest/meta-data"},
            b"",
        ),
        "/management/v3/assets/b": (200, {"Content-Type": "application/json"}, b"{}"),
    }
    with _Server(answers) as server:
        client = EDCManagementClient(
            endpoint=f"http://local.test:{server.port}/management"
        )
        assert client._request("GET", "/v3/assets/b").status_code == 200
        with pytest.raises(DestinationRefused):
            client._request("GET", "/v3/assets/a")
    assert server.paths == ["/management/v3/assets/b", "/management/v3/assets/a"]


# ------------------------------------------------------------ routes


@pytest.fixture
def harness(fresh):  # noqa: F811 - the dataspace route harness, imported above
    """The API over HTTP with an in-memory knowledge graph and a stand-in
    EDC (test_dataspace_endpoints.py)."""
    return fresh


def test_a_connection_to_a_private_host_is_not_saved(harness, policy):
    uri = EX + "private-connection"
    for host in ("internal.test", "http://metadata.test:8086"):
        response = harness.client.post(
            "/kg/connection",
            json={"uri": uri, "type": "mqtt", "host": host, "port": 1883},
            headers=_auth(harness, "alice"),
        )
        assert response.status_code == 422, response.text
        assert "internal.test" not in response.text
        assert (
            harness.kg_service.dataset.query(
                f"ASK {{ GRAPH ?g {{ <{uri}> ?p ?o }} }}"
            ).askAnswer
            is False
        )
    assert not harness.setup_connectors.connections


def test_a_connection_to_a_listed_host_is_saved(harness, policy, monkeypatch):
    policy("10.0.0.0/8")
    started = []
    monkeypatch.setattr(
        sys.modules["sindit.api.kg_endpoints"],
        "update_connection_node",
        lambda node, **kw: started.append(str(node.host)),
    )
    response = harness.client.post(
        "/kg/connection",
        json={"uri": EX + "listed", "type": "mqtt", "host": "internal.test"},
        headers=_auth(harness, "alice"),
    )
    assert response.status_code == 200, response.text
    assert started == ["internal.test"]


def test_an_ai_deployment_with_a_private_endpoint_is_not_saved(harness, policy):
    name = "sindit.api.ai_deployment_endpoints"
    saved = sys.modules.pop(name, None)
    try:
        importlib.import_module(name)  # its routes, on this test's app
        uri = EX + "private-deployment"
        response = harness.client.post(
            "/ai_deployment/deployment",
            json={"uri": uri, "endpointUrl": "http://metadata.test/latest"},
            headers=_auth(harness, "alice"),
        )
    finally:
        sys.modules.pop(name, None)
        if saved is not None:
            sys.modules[name] = saved
    assert response.status_code == 422, response.text
    assert "metadata.test" not in response.text
    assert (
        harness.kg_service.dataset.query(
            f"ASK {{ GRAPH ?g {{ <{uri}> ?p ?o }} }}"
        ).askAnswer
        is False
    )


def test_a_dataspace_with_a_private_edc_is_not_saved(harness, policy):
    uri = EX + "private-dataspace"
    response = harness.client.post(
        "/dataspace/management",
        json=_dataspace_body(uri, endpoint="http://internal.test/management"),
        headers=_auth(harness, "alice"),
    )
    assert response.status_code == 422, response.text
    assert not harness.registry


def test_a_refused_edc_counts_as_settled_and_is_marked_inactive(harness, policy):
    """A stored dataspace whose EDC endpoint is refused (stored before the
    policy, or by a host that resolves elsewhere now) does not start, is
    stored inactive and is not tried again at startup; a callback that names
    no workspace is not resolved for its URI meanwhile: another workspace's
    dataspace of that URI must not answer for it (BE-21)."""
    from sindit.knowledge_graph.dataspace_model import DataspaceManagement

    harness.setup_dataspace._refused.clear()
    uri = EX + "stored-dataspace"
    kg = harness.kg.for_graph(harness.workspaces["alice"])
    node = DataspaceManagement(
        **_dataspace_body(uri, endpoint="http://internal.test/management"),
        isActive=True,
    )
    kg.save_node(node)

    assert harness.setup_dataspace.start_missing_dataspaces("alice", kg) is True
    assert not harness.registry
    assert harness.setup_dataspace.dataspace_ownership_unknown(uri)
    assert kg.get_dataspace_node_by_uri(uri).isActive is False

    # Not built again by a later retry of the workspace.
    builds = list(FakeEDC.keys)
    assert harness.setup_dataspace.start_missing_dataspaces("alice", kg) is True
    assert FakeEDC.keys == builds

    policy("internal.test")
    assert harness.setup_dataspace.update_dataspace_node(
        kg.get_dataspace_node_by_uri(uri), username="alice", kg_connector=kg
    )


def test_a_connection_whose_host_is_refused_is_not_built(harness, policy):
    """A stored connection (or one changed with POST /kg/node) is not built
    when its host is refused: only its status is stored."""
    from sindit.knowledge_graph.graph_model import Connection

    kg = harness.kg.for_graph(harness.workspaces["alice"])
    node = Connection(
        uri=EX + "stored-connection", type="mqtt", host="metadata.test", port=1883
    )
    kg.save_node(node)
    kg.set_connection_status(str(node.uri), True)

    result = harness.setup_connectors.update_connection_node(
        node, username="alice", kg_connector=kg
    )

    assert result is None
    assert not harness.setup_connectors.connections
    assert kg.load_node_by_uri(str(node.uri)).isConnected is False


def test_refused_answers_name_no_address(policy):
    try:
        outbound.check_url("http://metadata.test/latest")
    except DestinationRefused as e:
        text = json.dumps(str(e))
    assert "169.254" not in text and "metadata.test" not in text


def test_a_dataspace_refused_when_it_starts_is_inactive_and_settled(
    harness, policy, monkeypatch
):
    """An EDC that redirects its health check to a refused destination: the
    dataspace is stored inactive and settled, as for a refused endpoint."""
    from sindit.knowledge_graph.dataspace_model import DataspaceManagement

    harness.setup_dataspace._refused.clear()
    policy("internal.test")

    def redirected(self):
        raise DestinationRefused("A redirect to another host or port is not followed")

    monkeypatch.setattr(FakeEDC, "health_check", redirected)
    uri = EX + "redirecting-dataspace"
    kg = harness.kg.for_graph(harness.workspaces["alice"])
    kg.save_node(
        DataspaceManagement(
            **_dataspace_body(uri, endpoint="http://internal.test/management"),
            isActive=True,
        )
    )

    assert harness.setup_dataspace.start_missing_dataspaces("alice", kg) is True
    assert not harness.registry
    assert kg.get_dataspace_node_by_uri(uri).isActive is False
    harness.setup_dataspace._refused.clear()


@pytest.mark.parametrize(
    "body",
    [
        {"host": "internal.test"},
        {"host": "http://metadata.test:8086"},
        {"endpointUrl": "http://metadata.test/latest"},
        {"endpoint": "http://internal.test/management"},
    ],
)
def test_an_update_to_a_refused_destination_changes_nothing(harness, policy, body):
    """``POST /kg/node`` rebuilds no AI invoker or dataspace connector, so a
    new endpoint is checked there: 422, the stored value stays."""
    from sindit.knowledge_graph.graph_model import Connection

    uri = EX + "updated-node"
    kg = harness.kg.for_graph(harness.workspaces["alice"])
    kg.save_node(Connection(uri=uri, type="mqtt", host="public.test"))

    response = harness.client.post(
        "/kg/node", json={"uri": uri, **body}, headers=_auth(harness, "alice")
    )

    assert response.status_code == 422, response.text
    assert str(kg.load_node_by_uri(uri).host) == "public.test"


@pytest.mark.parametrize(
    "url", ["http://metadata.test/latest", "http://internal.test:8080/predict"]
)
def test_a_deployment_update_to_a_refused_endpoint_changes_nothing(
    harness, policy, monkeypatch, url
):
    """B6.6: ``POST /kg/node`` rebuilds an AI deployment's invoker; a new
    ``endpointUrl`` the policy refuses answers 422 before anything is saved
    or rebuilt."""
    rebuilt = []
    monkeypatch.setattr(
        sys.modules["sindit.api.kg_endpoints"],
        "update_deployment_invoker",
        lambda node, **kw: rebuilt.append(str(node.endpointUrl)),
    )
    uri = EX + "patched-deployment"
    kg = harness.kg.for_graph(harness.workspaces["alice"])
    kg.save_node(AIModelDeployment(uri=uri, endpointUrl="http://public.test/predict"))

    response = harness.client.post(
        "/kg/node",
        json={"uri": uri, "endpointUrl": url},
        headers=_auth(harness, "alice"),
    )

    assert response.status_code == 422, response.text
    assert str(kg.load_node_by_uri(uri).endpointUrl) == "http://public.test/predict"
    assert rebuilt == []

    response = harness.client.post(
        "/kg/node",
        json={"uri": uri, "endpointUrl": "http://public.test/v2"},
        headers=_auth(harness, "alice"),
    )

    assert response.status_code == 200, response.text
    assert rebuilt == ["http://public.test/v2"]


def test_an_mqtt_or_postgresql_host_given_as_url_is_not_saved(harness, policy):
    for kind in ("mqtt", "postgresql"):
        response = harness.client.post(
            "/kg/connection",
            json={"uri": EX + kind, "type": kind, "host": "http://public.test"},
            headers=_auth(harness, "alice"),
        )
        assert response.status_code == 422, response.text


def _patch_connection(harness, monkeypatch, stored, body, query=""):
    """Store connection ``stored``, send ``body`` to ``POST /kg/node``;
    the response, the connection as stored after it, and the runtimes
    rebuilt (the hosts given to ``update_connection_node``)."""
    from sindit.knowledge_graph.graph_model import Connection

    rebuilt = []
    monkeypatch.setattr(
        sys.modules["sindit.api.kg_endpoints"],
        "update_connection_node",
        lambda node, **kw: rebuilt.append(str(node.host)),
    )
    uri = EX + "patched-connection"
    kg = harness.kg.for_graph(harness.workspaces["alice"])
    kg.save_node(Connection(uri=uri, port=1883, **stored))
    response = harness.client.post(
        "/kg/node" + query,
        json={"uri": uri, **body},
        headers=_auth(harness, "alice"),
    )
    return response, kg.load_node_by_uri(uri), rebuilt


@pytest.mark.parametrize("kind", ["mqtt", "postgresql", "MQTT"])
@pytest.mark.parametrize(
    "host", ["http://public.test", "https://public.test:8883", "http://internal.test"]
)
def test_an_mqtt_or_postgresql_host_patched_to_a_url_is_not_saved(
    harness, policy, monkeypatch, kind, host
):
    """B6.5: the host of a stored MQTT or PostgreSQL connection is checked
    with its type, as on create: a URL is refused (422), nothing changes."""
    response, stored, rebuilt = _patch_connection(
        harness, monkeypatch, {"type": kind, "host": "public.test"}, {"host": host}
    )

    assert response.status_code == 422, response.text
    assert str(stored.host) == "public.test"
    assert rebuilt == []


@pytest.mark.parametrize("query", ["", "?overwrite=false"])
def test_a_type_patched_to_mqtt_checks_the_stored_host(
    harness, policy, monkeypatch, query
):
    """A new type is checked with the stored host: an InfluxDB connection
    with a URL host cannot become an MQTT connection (also when the type is
    added rather than replaced)."""
    response, stored, rebuilt = _patch_connection(
        harness,
        monkeypatch,
        {"type": "influxdb", "host": "http://public.test"},
        {"type": "mqtt"},
        query,
    )

    assert response.status_code == 422, response.text
    assert str(stored.type) == "influxdb"
    assert rebuilt == []


@pytest.mark.parametrize(
    "added, body",
    [
        ({"host": "http://public.test"}, {"type": "mqtt"}),
        ({"type": "mqtt"}, {"host": "http://public.test:8086"}),
    ],
)
def test_every_stored_host_and_type_counts(harness, policy, monkeypatch, added, body):
    """A connection keeps several hosts or types after an update with
    ``overwrite=false``: each kept host is checked with each type, not only
    the one the node loads with."""
    from sindit.knowledge_graph.graph_model import Connection

    rebuilt = []
    monkeypatch.setattr(
        sys.modules["sindit.api.kg_endpoints"],
        "update_connection_node",
        lambda node, **kw: rebuilt.append(str(node.host)),
    )
    uri = EX + "several-values"
    kg = harness.kg.for_graph(harness.workspaces["alice"])
    kg.save_node(Connection(uri=uri, type="influxdb", host="public.test"))
    kg.update_node({"uri": uri, **added}, overwrite=False)

    def stored():
        values = kg.stored_values(uri, ("type", "host"), Connection)
        return {key: set(terms) for key, terms in values.items()}

    before = stored()

    response = harness.client.post(
        "/kg/node", json={"uri": uri, **body}, headers=_auth(harness, "alice")
    )

    assert response.status_code == 422, response.text
    assert stored() == before
    assert rebuilt == []


def test_a_cleared_host_is_not_checked(harness, policy, monkeypatch):
    """A host sent as null is removed, also with ``overwrite=false``: the
    URL it removes does not refuse the new type."""
    response, stored, rebuilt = _patch_connection(
        harness,
        monkeypatch,
        {"type": "influxdb", "host": "http://public.test"},
        {"type": "mqtt", "host": None},
        "?overwrite=false",
    )

    assert response.status_code == 200, response.text
    assert stored.host is None


def test_a_url_host_is_saved_with_a_new_type_that_takes_one(
    harness, policy, monkeypatch
):
    """The new type, not the stored one, decides when the body changes both:
    an MQTT connection made an InfluxDB one with a URL host is saved and its
    runtime rebuilt (B3.3)."""
    response, stored, rebuilt = _patch_connection(
        harness,
        monkeypatch,
        {"type": "mqtt", "host": "public.test"},
        {"type": "influxdb", "host": "http://public.test:8086"},
    )

    assert response.status_code == 200, response.text
    assert (str(stored.type), str(stored.host)) == (
        "influxdb",
        "http://public.test:8086",
    )
    assert rebuilt == ["http://public.test:8086"]


@pytest.mark.parametrize("kind", ["mqtt", "postgresql"])
def test_an_allowed_host_is_saved_and_the_runtime_rebuilt(
    harness, policy, monkeypatch, kind
):
    policy("10.0.0.0/8")
    response, stored, rebuilt = _patch_connection(
        harness, monkeypatch, {"type": kind, "host": "public.test"}, {"host": PRIVATE}
    )

    assert response.status_code == 200, response.text
    assert str(stored.host) == PRIVATE
    assert rebuilt == [PRIVATE]


def test_a_patched_host_of_a_missing_node_answers_as_before(harness, policy):
    """No stored connection to take the type from: the host is checked as
    any host, and a node that is not stored answers 404."""
    for host, status in (("internal.test", 422), ("http://public.test", 404)):
        response = harness.client.post(
            "/kg/node",
            json={"uri": EX + "not-stored", "host": host},
            headers=_auth(harness, "alice"),
        )
        assert response.status_code == status, response.text


def test_an_on_demand_inference_of_a_refused_deployment_answers_422(
    harness, policy, monkeypatch
):
    """Without an invoker (it was refused), the call names the refusal, not
    a missing endpointUrl."""
    import sindit.ai_inference.setup_ai_inference as setup_ai
    from sindit.ai_inference.ai_inference_property_invoker import InferenceFailed
    from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
    from sindit.knowledge_graph.ai_inference_model import AIInferenceProperty

    kg = harness.kg.for_graph(harness.workspaces["alice"])
    deployment = EX + "refused-deployment"
    prediction = EX + "refused-prediction"
    kg.save_node(
        AIModelDeployment(uri=deployment, endpointUrl="http://metadata.test/latest")
    )
    kg.save_node(
        AIInferenceProperty(
            uri=prediction, inferenceDeployment=URIRefNode(uri=deployment)
        )
    )
    node = kg.load_node_by_uri(deployment)
    assert (
        setup_ai.update_deployment_invoker(node, username="alice", kg_connector=kg)
        is None
    )
    monkeypatch.setattr(
        setup_ai, "update_inference_property_node", lambda *a, **kw: None
    )
    # The reason is the one the build met, whatever the name resolves to now.
    monkeypatch.setattr(outbound, "_getaddrinfo", _unresolvable)

    try:
        with pytest.raises(InferenceFailed) as raised:
            setup_ai.invoke_and_update(prediction, username="alice", kg_connector=kg)
        assert raised.value.status_code == 422
    finally:
        setup_ai._refused_deployments.clear()


def _unresolvable(host, port, *args, **kwargs):
    raise socket.gaierror(socket.EAI_NONAME, "unknown in this test")


def test_a_redirect_keeps_scheme_host_and_port():
    same = outbound._same_origin
    assert same("http://edc.test/a", "http://EDC.test:80/b")
    assert not same("http://edc.test/a", "https://edc.test/b")
    assert not same("https://edc.test/a", "https://edc.test:8443/b")
    assert not same("https://edc.test/a", "https://other.test/b")


def test_a_refused_dataspace_saved_again_keeps_callbacks_closed_meanwhile(
    harness, policy, monkeypatch
):
    """While a refused dataspace is built again, a callback naming no
    workspace still finds its ownership unknown."""
    from sindit.knowledge_graph.dataspace_model import DataspaceManagement

    setup = harness.setup_dataspace
    uri = EX + "rebuilt-dataspace"
    kg = harness.kg.for_graph(harness.workspaces["alice"])
    node = DataspaceManagement(
        **_dataspace_body(uri, endpoint="http://internal.test/management")
    )
    kg.save_node(node)
    try:
        assert (
            setup.update_dataspace_node(node, username="alice", kg_connector=kg) is None
        )
        policy("internal.test")
        seen = []
        build = setup._build_connector_from_node

        def building(*args, **kwargs):
            seen.append(setup.dataspace_ownership_unknown(uri))
            return build(*args, **kwargs)

        monkeypatch.setattr(setup, "_build_connector_from_node", building)
        assert setup.update_dataspace_node(node, username="alice", kg_connector=kg)
        assert seen == [True]
        assert not setup.dataspace_ownership_unknown(uri)
    finally:
        setup._refused.clear()


def test_an_allowed_edc_redirect_stays_on_its_origin(policy):
    """The management key and a re-sent body reach no other server, also an
    allowed one; a redirect on the same origin is followed."""
    policy("local.test")
    with _Server({}) as other:
        answers = {
            "/management/v3/moved": (307, {"Location": "/management/v3/here"}, b""),
            "/management/v3/here": (200, {}, b"{}"),
            "/management/v3/away": (
                307,
                {"Location": f"http://local.test:{other.port}/steal"},
                b"",
            ),
        }
        with _Server(answers) as server:
            client = EDCManagementClient(
                endpoint=f"http://local.test:{server.port}/management",
                auth_key="made-up-key",
            )
            assert client._request("POST", "/v3/moved", json_body={}).status_code == 200
            with pytest.raises(DestinationRefused):
                client._request("POST", "/v3/away", json_body={"key": "callback"})
    assert other.paths == []
    assert server.paths == [
        "/management/v3/moved",
        "/management/v3/here",
        "/management/v3/away",
    ]


def test_no_proxy_from_the_environment_is_used(policy, monkeypatch, request):
    """A proxy would resolve the destination itself, past the policy."""
    policy("local.test")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    answers = {"/predict": (200, {"Content-Type": "application/json"}, b"{}")}
    with _Server(answers) as server:
        url = f"http://local.test:{server.port}/predict"
        assert _invoker(url).invoke({"x": 1}) == {}
    assert server.paths == ["/predict"]

    connects = request.getfixturevalue("connects")
    monkeypatch.setattr(botocore.endpoint.time, "sleep", lambda seconds: None)
    connector = _s3("public.test")
    connector.start(no_update_connection_status=True)
    proxies = connector.client._endpoint.http_session._proxy_config
    assert proxies.proxy_url_for(connector.endpoint_url) is None
    assert connects and connects[0] == (PUBLIC, 9000)


def test_a_postgresql_connector_stops_polling_when_its_host_is_refused(
    policy, monkeypatch
):
    """Refused when it reconnects (the name resolves to a private address
    now): no outage to retry, so polling ends."""
    calls = []
    connector = _postgresql("internal.test", monkeypatch, calls)
    connector.reconnect_delay = 0.01
    with pytest.raises(DestinationRefused):
        connector._try_connect("could not connect")

    thread = threading.Thread(
        target=connector.update_property, args=(threading.Event(), None)
    )
    thread.start()
    thread.join(5)
    assert not thread.is_alive() and calls == []


def test_an_allowed_link_local_address_keeps_its_interface(policy, monkeypatch):
    def scoped(host, port, *args, **kwargs):
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1%eth0", port))]

    monkeypatch.setattr(outbound, "_getaddrinfo", scoped)
    policy("fe80::/10")
    made = []
    outbound.open_connection("sensor.test", 1883, lambda a, p: made.append((a, p)))
    assert made == [("fe80::1%eth0", 1883)]
