"""S3 connector robustness (B3.1b): no default credentials (BE-38), a restart
keeps the URL refresh thread running (BE-43), an object is looked up by its
key whatever the size of the bucket (BE-44), and the ``secure`` setting
decides TLS on any port (BE-45).

Before this fix a connection without an access key or secret logged in with
MinIO's root defaults, ``start()`` after ``stop()`` left the stop event set so
presigned URLs were no longer refreshed, the key check listed only the first
1000 objects (and took any error for "missing"), and ``secure`` was replaced
by "port 443 or an https:// host".

boto3 is replaced by an in-memory fake; no S3 service is contacted.
"""

import threading
import types

import pytest
from botocore.exceptions import ClientError

import sindit.connectors.connector_s3 as connector_s3
import sindit.connectors.property_s3 as property_s3
from sindit.connectors.connector_s3 import S3Connector, S3ConnectorBuilder

URI = "http://example.org/test#s3-connection"
BUCKET = "bucket"
ACCESS_KEY = "access-id"
SECRET = "only-for-this-test"  # nosec - a test value, not a credential


def _client_error(status, code):
    return ClientError(
        {
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "HeadObject",
    )


class FakeS3Client:
    """A bucket of ``count`` objects. Like S3, a listing returns at most 1000
    of them; ``head_object`` looks up one key. ``head_error`` makes it fail."""

    def __init__(self, count=0, head_error=None, **kwargs):
        self.kwargs = kwargs
        self.keys = [f"objects/{i:05d}" for i in range(count)]
        self.head_error = head_error
        self.presigned = []

    def list_buckets(self):
        return {"Buckets": [{"Name": BUCKET}]}

    def list_objects_v2(self, Bucket, **_):
        return {"Contents": [{"Key": k} for k in self.keys[:1000]]}

    def head_object(self, Bucket, Key):
        if self.head_error is not None:
            raise self.head_error
        if Bucket != BUCKET or Key not in self.keys:
            raise _client_error(404, "404")
        return {"ContentLength": 1}

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        self.presigned.append(operation)
        return f"https://s3.invalid/{operation}/{Params['Bucket']}/{Params['Key']}"

    def close(self):
        pass


@pytest.fixture
def boto(monkeypatch):
    """Records every boto3 client made; ``boto.next`` is the next one."""
    made = []
    state = types.SimpleNamespace(made=made, next=None)

    def client(service, **kwargs):
        assert service == "s3"
        fake = state.next or FakeS3Client()
        state.next = None
        fake.kwargs = kwargs
        made.append(fake)
        return fake

    monkeypatch.setattr(connector_s3, "boto3", types.SimpleNamespace(client=client))
    return state


def _build(host="minio.invalid", port=9000, configuration=None, **credentials):
    credentials = {"username": ACCESS_KEY, "password": SECRET, **credentials}
    return S3ConnectorBuilder().build(
        host=host, port=port, uri=URI, configuration=configuration, **credentials
    )


# ------------------------------------------------------------------- BE-38


@pytest.mark.parametrize(
    "credentials",
    [{"password": None}, {"username": None}, {"username": None, "password": None}],
    ids=["no secret", "no access key", "neither"],
)
def test_missing_credentials_are_refused(boto, credentials):
    """create_connector passes ``password=None`` when a connection has no
    passwordPath (an unresolvable one raises UnresolvedSecret before, B1.6a):
    the connector is not built, so it never logs in with default
    credentials or the server's own."""
    with pytest.raises(ValueError, match="access key id"):
        _build(**credentials)

    with pytest.raises(ValueError):
        S3Connector(host="minio.invalid", port=9000)
    assert boto.made == []


def test_the_configured_credentials_reach_the_client(boto):
    connector = _build()
    connector.start(no_update_connection_status=True)
    try:
        (client,) = boto.made
        assert client.kwargs["aws_access_key_id"] == ACCESS_KEY
        assert client.kwargs["aws_secret_access_key"] == SECRET
    finally:
        connector.stop(no_update_connection_status=True)


# ------------------------------------------------------------------- BE-43


def test_a_restart_keeps_the_url_refresh_thread_alive(boto):
    connector = _build()
    connector.expiration = 0.01  # refresh at once and often
    refreshed = threading.Event()
    connector.notify = refreshed.set

    connector.start(no_update_connection_status=True)
    assert refreshed.wait(5)
    connector.stop(no_update_connection_status=True)

    refreshed.clear()
    connector.start(no_update_connection_status=True)
    try:
        assert refreshed.wait(5), "the URL refresh thread exited after a restart"
        assert connector.thread.is_alive()
    finally:
        connector.stop(no_update_connection_status=True)
    assert connector.thread is None


def test_stop_before_start_does_not_raise(boto):
    connector = _build()
    connector.stop(no_update_connection_status=True)
    assert boto.made == []


# ------------------------------------------------------------------- BE-44


def _started(boto, client):
    boto.next = client
    connector = _build()
    connector.update_property = lambda: None  # no URL refresh thread
    connector.start(no_update_connection_status=True)
    return connector


def _property(connector, key):
    prop = property_s3.S3Property(uri=URI + "/property", bucket=BUCKET, key=key)
    prop.connector = connector
    return prop


def test_the_key_check_finds_object_1001(boto):
    client = FakeS3Client(count=1001)
    connector = _started(boto, client)
    assert client.keys[1000] not in [
        o["Key"] for o in connector.list_objects(BUCKET)["Contents"]
    ]

    assert _property(connector, client.keys[1000])._key_exists(connector) is True
    assert _property(connector, "objects/missing")._key_exists(connector) is False


@pytest.mark.parametrize("status, code", [(404, "NoSuchKey"), (404, "NoSuchBucket")])
def test_a_missing_object_or_bucket_is_not_found(boto, status, code):
    connector = _started(boto, FakeS3Client(head_error=_client_error(status, code)))

    assert _property(connector, "objects/any")._key_exists(connector) is False


def test_other_errors_are_not_taken_for_a_missing_object(boto, monkeypatch):
    """Access denied (or any error but "not found") is raised by the check,
    and the property offers no upload URL over an object that may exist."""
    client = FakeS3Client(head_error=_client_error(403, "AccessDenied"))
    connector = _started(boto, client)
    registered = []
    monkeypatch.setattr(property_s3._upload_poller, "register", registered.append)
    prop = _property(connector, "objects/any")
    # A download URL published before: a failed check leaves it as it is.
    prop.value, prop.timestamp = "https://s3.invalid/get_object/earlier", "then"

    with pytest.raises(ClientError):
        prop._key_exists(connector)
    prop.update_value(connector)

    assert client.presigned == []
    assert (prop.value, prop.timestamp) == (
        "https://s3.invalid/get_object/earlier",
        "then",
    )
    assert registered == []


def test_a_failed_key_check_logs_no_bucket_or_key(boto, caplog):
    """Round 1 finding 2: the error's message can hold the request URL."""
    error = _client_error(403, "AccessDenied")
    error.args = ("https://minio.invalid/bucket/private/report.pdf denied",)
    connector = _started(boto, FakeS3Client(head_error=error))
    prop = _property(connector, "private/report.pdf")

    prop.update_value(connector)

    assert "ClientError (code AccessDenied, HTTP status 403)" in caplog.text
    assert "private/report.pdf" not in caplog.text


# ------------------------------------------------------------------- BE-45


@pytest.mark.parametrize(
    "host, port, secure, endpoint",
    [
        ("minio.invalid", 9443, "true", "https://minio.invalid:9443"),
        ("minio.invalid", "9443", True, "https://minio.invalid:9443"),
        ("minio.invalid", 443, "false", "http://minio.invalid:443"),
        ("minio.invalid", 9000, "False", "http://minio.invalid:9000"),
        ("minio.invalid", 443, None, "https://minio.invalid"),
        ("minio.invalid", 9000, None, "http://minio.invalid:9000"),
        ("https://minio.invalid", 9000, None, "https://minio.invalid:9000"),
        ("minio.invalid", 443, "TRUE", "https://minio.invalid"),
        ("minio.invalid", 9443, " True ", "https://minio.invalid:9443"),
        ("minio.invalid", 9443, 1, "https://minio.invalid:9443"),
        ("minio.invalid", 443, "0", "http://minio.invalid:443"),
        ("minio.invalid", 443, "", "https://minio.invalid"),
        ("https://minio.invalid", 9443, "true", "https://minio.invalid:9443"),
        ("http://minio.invalid", 9000, "false", "http://minio.invalid:9000"),
        # Unset: a host given as a URL keeps its scheme, also on port 443.
        ("http://minio.invalid", 443, None, "http://minio.invalid:443"),
    ],
)
def test_the_secure_setting_decides_tls_on_any_port(boto, host, port, secure, endpoint):
    configuration = None if secure is None else {"secure": secure}
    connector = _build(host=host, port=port, configuration=configuration)
    connector.update_property = lambda: None
    connector.start(no_update_connection_status=True)

    assert connector.endpoint_url == endpoint
    assert connector.secure is endpoint.startswith("https://")
    (client,) = boto.made
    assert client.kwargs["endpoint_url"] == endpoint
    connector.stop(no_update_connection_status=True)


@pytest.mark.parametrize(
    "host, secure",
    [("http://minio.invalid", "true"), ("https://minio.invalid", "false")],
)
def test_secure_contradicting_the_hosts_scheme_is_refused(boto, host, secure):
    with pytest.raises(ValueError, match="secure"):
        _build(host=host, configuration={"secure": secure})
    assert boto.made == []


@pytest.mark.parametrize("secure", ["yes", "TRUE!", 2, "on"])
def test_an_unknown_secure_value_is_refused_not_taken_for_false(boto, secure):
    """Round 1 finding 1: "TRUE" on port 443 used to mean no TLS; a value
    that is neither true nor false raises instead of selecting HTTP."""
    with pytest.raises(ValueError, match="secure must be true or false"):
        _build(host="minio.invalid", port=443, configuration={"secure": secure})
    assert boto.made == []
