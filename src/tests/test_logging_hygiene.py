"""Logging hygiene (B4.2: BE-31, BE-75).

- BE-31: no presigned S3 URL, MQTT payload or model endpoint key reaches the
  log, also at DEBUG and also when the error that is logged quotes it (the
  KG connector's wrappers put the failed value or GraphDB's answer into
  their texts); the Docker image and Compose file log at INFO.
- BE-75: the error for a missing required environment variable names it.

No service is needed: the knowledge graph, the S3 connector and the MQTT
client are stand-ins.
"""

import logging
import re
import types
from pathlib import Path

import pytest
import requests
from botocore.exceptions import ClientError
from dotenv import dotenv_values

from sindit.connectors import connector_influxdb, connector_mqtt, connector_s3
from sindit.connectors.connector_mqtt import MQTTConnector
from sindit.connectors.connector_postgresql import UnusableQuery, check_read_query
from sindit.connectors.property_mqtt import MQTTProperty
from sindit.connectors.property_s3 import S3Property
from sindit.dataspace.edc_client import EDCManagementClient
from sindit.knowledge_graph.graph_model import StreamingProperty
from sindit.util import client_api, outbound
from sindit.util.environment_and_configuration import get_environment_variable
from sindit.util.log import error_summary, log_error, node_ref, redact_url

EX = "http://example.org/b4-2#"
# What a presigned URL looks like; the signature is made up.
SIGNATURE = "0123456789abcdef" * 4
PRESIGNED = (
    "http://minio.invalid:9000/bucket/reports/report.pdf"
    "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=made-up%2F20261208"
    f"&X-Amz-Expires=3600&X-Amz-SignedHeaders=host&X-Amz-Signature={SIGNATURE}"
)
PAYLOAD = '{"temperature": 21.5, "operator": "payload-only-text"}'
REPO = Path(__file__).resolve().parents[2]


def _logged(caplog) -> str:
    """Every record as the backend's handler writes it."""
    handler = logging.Formatter("%(levelname)s %(funcName)s %(message)s")
    return "\n".join(handler.format(r) for r in caplog.records)


class QuotingKG:
    """Stands in for the KG connector; a write fails with a text that quotes
    the value, as the connector's wrappers do ("Failed to update the node.
    Reason: ..." around an error quoting it)."""

    def __init__(self, node=None):
        self.node = node

    def load_node_by_uri(self, uri, **kwargs):
        return self.node.model_copy(deep=True) if self.node is not None else None

    def _fail(self, node):
        try:
            raise ValueError(f"Not a string: {node.propertyValue!r}")
        except ValueError as e:
            raise Exception(f"Failed to update the node. Reason: {e}")

    def update_node_if_matches(self, node, **kwargs):
        self._fail(node)

    def update_node_values(self, node, keys, match_text=None):
        self._fail(node)

    def set_connection_status(self, uri, is_connected):
        pass


class FakeS3Connector:
    uri = EX + "s3-connection"

    def create_presigned_url_for_upload_object(self, **kwargs):
        return PRESIGNED

    def create_presigned_url_for_download_object(self, **kwargs):
        return PRESIGNED


# --- BE-31: presigned URLs -------------------------------------------------


@pytest.mark.parametrize("mode", ["upload", "download"])
def test_no_presigned_url_is_logged_when_storing_it_fails(caplog, mode):
    prop = S3Property(
        uri=EX + "s3-property",
        bucket="bucket",
        key="reports/report.pdf",
        kg_connector=QuotingKG(),
    )
    prop.connector = FakeS3Connector()

    with caplog.at_level(logging.DEBUG, logger="sindit"):
        if mode == "upload":
            prop._generate_upload_url(prop.connector)
        else:
            prop._generate_download_url(prop.connector)

    logged = _logged(caplog)
    assert f"Failed to store the {mode} URL for {node_ref(prop.uri)}" in logged
    assert SIGNATURE not in logged
    assert "X-Amz-" not in logged
    assert prop.value == PRESIGNED  # the URL itself is still kept


def test_an_s3_error_is_logged_with_its_code_and_status():
    error = ClientError(
        {
            "Error": {"Code": "AccessDenied", "Message": f"no: {PRESIGNED}"},
            "ResponseMetadata": {"HTTPStatusCode": 403},
        },
        "PutObject",
    )
    summary = error_summary(error)
    assert summary.startswith("ClientError (code AccessDenied, HTTP status 403)")
    assert SIGNATURE not in summary


def test_an_s3_error_code_that_is_not_known_is_not_logged():
    error = ClientError(
        {
            "Error": {"Code": PRESIGNED, "Message": "made up"},
            "ResponseMetadata": {"HTTPStatusCode": 400},
        },
        "PutObject",
    )
    summary = error_summary(error)
    assert summary.startswith("ClientError (code other, HTTP status 400)")
    assert SIGNATURE not in summary


class FakeBoto3Client:
    def list_buckets(self):
        raise ClientError(
            {"Error": {"Code": "InvalidAccessKeyId"}, "ResponseMetadata": {}},
            "ListBuckets",
        )


def test_the_s3_endpoint_is_logged_without_user_info(monkeypatch, caplog):
    monkeypatch.setattr(
        connector_s3.boto3, "client", lambda *args, **kwargs: FakeBoto3Client()
    )
    connector = connector_s3.S3Connector(
        host="http://minio-user:minio-secret@minio.invalid",
        port=9000,
        access_key_id="made-up-id",
        secret_access_key="made-up-key",
        uri=EX + "s3",
    )
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        connector.start()

    logged = _logged(caplog)
    assert "Endpoint URL: http://minio.invalid:9000" in logged
    assert "client not started: ClientError (code InvalidAccessKeyId" in logged
    assert "minio-secret" not in logged and "minio-user" not in logged


class FakeInfluxDBClient:
    def __init__(self, **kwargs):
        pass

    def ping(self):
        return True

    def close(self):
        pass


def test_the_influxdb_host_is_logged_without_user_info(monkeypatch, caplog):
    monkeypatch.setattr(connector_influxdb, "InfluxDBClient", FakeInfluxDBClient)
    connector = connector_influxdb.InfluxDBConnector(
        host="http://influx-user:influx-secret@influx.invalid",
        token="made-up-token",
        uri=EX + "influx",
    )
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        connector.start()
        connector.stop()

    logged = _logged(caplog)
    assert "connected to InfluxDB http://influx.invalid:8086" in logged
    assert "influx-secret" not in logged and "influx-user" not in logged


def test_the_edc_endpoint_and_request_error_are_not_logged(monkeypatch, caplog):
    """A health check of an EDC that cannot be reached logs the request and
    the error type, not the endpoint's user info or query, nor the text of
    the request error (which quotes the URL)."""
    endpoint = "http://edc-user:edc-secret@edc.invalid/management?key=edc-key"
    shown = "http://edc.invalid/management"

    def refused(url, **kwargs):
        raise requests.ConnectionError(f"cannot reach {url}")

    monkeypatch.setattr(outbound.checked_requests, "post", refused)
    monkeypatch.setattr(client_api.time, "sleep", lambda seconds: None)
    client = EDCManagementClient(endpoint=endpoint, auth_key="made-up-key")

    with caplog.at_level(logging.DEBUG, logger="sindit"):
        assert client.health_check() is False

    logged = _logged(caplog)
    assert "EDC health check failed: EDCManagementClientError(" in logged
    assert shown in logged
    for secret in ("edc-secret", "edc-user", "edc-key", "made-up-key"):
        assert secret not in logged


def test_an_edc_endpoint_without_scheme_is_refused_without_its_text():
    """Without a scheme, the endpoint is no URL the backend calls (BE-69):
    refused when the client is built, and the error names nothing of it."""
    endpoint = "edc-user:edc-secret@edc.invalid/management?key=edc-key"
    with pytest.raises(outbound.DestinationRefused) as raised:
        EDCManagementClient(endpoint=endpoint, auth_key="made-up-key")
    for part in ("edc-secret", "edc-user", "edc-key", "edc.invalid"):
        assert part not in str(raised.value)


def test_a_failed_get_logs_neither_its_arguments_nor_its_query(monkeypatch, caplog):
    def refused(url, **kwargs):
        raise requests.ConnectionError(f"cannot reach {url}")

    monkeypatch.setattr(client_api.requests, "get", refused)
    api = client_api.ClientAPI("http://service.invalid")

    with caplog.at_level(logging.DEBUG, logger="sindit"), pytest.raises(
        requests.ConnectionError
    ):
        api.get_json("/items?token=query-key", retries=0, headers={"X": "header-key"})

    logged = _logged(caplog)
    assert "Failed to execute GET http://service.invalid/items: ConnectionError" in (
        logged
    )
    assert "query-key" not in logged and "header-key" not in logged


def test_redact_url_keeps_scheme_host_and_path_only():
    assert (
        redact_url(PRESIGNED) == "http://minio.invalid:9000/bucket/reports/report.pdf"
    )
    assert (
        redact_url("https://user:secret@model.invalid/predict?code=key#part")
        == "https://model.invalid/predict"
    )
    assert redact_url("http://[::1]:8080/x?y=1") == "http://[::1]:8080/x"
    for not_http in (
        "user:secret@host/path",
        "//user:secret@host/path",
        "ftp://user:secret@host/path",
        "http://[::1/x",
    ):
        assert redact_url(not_http) == "<not an HTTP URL>"


# --- BE-31: MQTT payloads --------------------------------------------------


class FakeClient:
    def __init__(self, *args, **kwargs):
        pass

    def username_pw_set(self, username, password):
        pass

    def subscribe(self, topic):
        pass


def test_no_mqtt_payload_is_logged(monkeypatch, caplog):
    """The message (DEBUG) and the failed write of its value (ERROR) are
    logged without the payload."""
    monkeypatch.setattr(connector_mqtt.mqtt, "Client", FakeClient)
    uri = EX + "temperature"
    node = StreamingProperty(
        uri=uri, streamingTopic="factory/t", streamingPath="operator"
    )
    kg = QuotingKG(node)
    connector = MQTTConnector(uri=EX + "mqtt", kg_connector=kg)
    connector.attach(
        MQTTProperty(
            uri=uri, topic="factory/t", path_or_code="operator", kg_connector=kg
        )
    )

    message = types.SimpleNamespace(topic="factory/t", payload=PAYLOAD.encode())
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        connector._on_message(connector.client, None, message)

    logged = _logged(caplog)
    assert f"message of {len(PAYLOAD)} bytes on topic factory/t" in logged
    assert f"Failed to save node {node_ref(uri)} to KG" in logged
    assert "payload-only-text" not in logged


# --- How errors are logged -------------------------------------------------


def test_log_error_names_types_and_place_but_not_texts(caplog):
    # Built here, so the source lines in the frames do not hold them.
    inner, outer = "inner" + "-text", "outer" + "-text"

    def fails():
        try:
            raise KeyError(inner)
        except KeyError as e:
            raise RuntimeError(outer) from e

    with caplog.at_level(logging.DEBUG, logger="sindit"):
        try:
            fails()
        except RuntimeError as e:
            log_error("Work on %s failed", e, EX + "node%20x")

    error, frames = caplog.records
    assert error.levelno == logging.ERROR
    message = error.getMessage()
    assert message.startswith(f"Work on {EX}node%20x failed: RuntimeError <- KeyError")
    assert re.search(r"at test_logging_hygiene\.py:\d+ in fails$", message)
    # The caller is the record's place, not the helper.
    assert error.funcName == frames.funcName
    assert error.funcName == "test_log_error_names_types_and_place_but_not_texts"
    assert frames.levelno == logging.DEBUG
    assert "raise KeyError" in frames.getMessage()
    assert "inner-text" not in _logged(caplog)
    assert "outer-text" not in _logged(caplog)


def test_an_http_error_is_logged_with_its_status_but_not_its_url():
    response = requests.Response()
    response.status_code = 500
    response.url = "http://model.invalid/predict?code=endpoint-key"
    try:
        response.raise_for_status()
    except requests.HTTPError as e:
        summary = error_summary(e)
    assert summary.startswith("HTTPError (HTTP status 500)")
    assert "endpoint-key" not in summary


def test_texts_made_for_the_log_are_quoted():
    """A query the connector refuses is logged with the reason, which quotes
    nothing of the query."""
    with pytest.raises(UnusableQuery) as raised:
        check_read_query("DELETE FROM readings WHERE id = 42")
    summary = error_summary(raised.value)
    assert summary.startswith("UnusableQuery('The query must be a read query")
    assert "readings" not in summary


def test_a_postgresql_error_is_logged_with_its_sqlstate():
    class FakePostgreSQLError(Exception):
        pgcode = "42601"  # syntax_error

    summary = error_summary(FakePostgreSQLError('at or near "readings"'))
    assert summary == "FakePostgreSQLError (SQLSTATE 42601)"


# --- BE-31: INFO as the image default --------------------------------------


def test_the_image_and_compose_log_at_info():
    dockerfile = (REPO / "Dockerfile").read_text()
    assert re.findall(r"LOG_LEVEL='(\w+)'", dockerfile) == ["INFO"]
    env = REPO / "src/sindit/environment_and_configuration"
    assert dotenv_values(env / "docker_environment_backend.env")["LOG_LEVEL"] == "INFO"


# --- BE-75: the missing variable is named ----------------------------------


def test_a_missing_required_variable_is_named(monkeypatch):
    monkeypatch.delenv("SINDIT_B4_2_MISSING", raising=False)
    with pytest.raises(Exception) as raised:
        get_environment_variable("SINDIT_B4_2_MISSING")
    assert "SINDIT_B4_2_MISSING" in str(raised.value)
    assert "{key}" not in str(raised.value)
