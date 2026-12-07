"""S3 property operations never delete the stored object (BE-17), and a
replaced S3 property stays registered with the upload poller (BE-46).

Before this fix every replacement of an S3 property detached the old instance,
and detaching cleaned it up with ``delete_s3_object=True``: re-saving the
property (``POST /kg/s3_object``), refreshing it or all properties with
``replace=true``, and deleting the property node deleted the object from the
bucket while the knowledge graph still pointed to it. That includes a bulk
refresh after the property's connection changed from A to B in the knowledge
graph while it was still attached to A (!10 review finding 17). And the old
instance's ``__del__`` unregistered the property's URI from the upload poller,
so the replacement no longer noticed an upload.

The routes are tested over HTTP without GraphDB, as in
test_dataspace_endpoints.py: the API modules are imported against a stand-in
``sindit.initialize_kg_connectors`` whose ``SINDITKGConnector`` runs its SPARQL
on an in-memory rdflib dataset. The S3 client (boto3) is replaced by an
in-memory fake that records deletions; the connectors' background work runs
inline, and the poller's thread is not started.
"""

import gc
import importlib
import json
import secrets
import sys
import threading
import types
from pathlib import Path
from unittest import mock

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from passlib.context import CryptContext
from rdflib import Dataset

import sindit.connectors.connector_s3 as connector_s3
import sindit.connectors.property_s3 as property_s3
import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.knowledge_graph.graph_model import S3ObjectProperty
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

# The fixture stops the poller from starting threads; the worker tests need it.
_START_POLLING = property_s3.S3UploadPoller._start_polling

USER = "alice"
PASSWORD = "only-for-this-test"
EX = "http://example.org/test#"
CONNECTION_A, CONNECTION_B = EX + "connection-a", EX + "connection-b"
PROPERTY = EX + "s3-property"
BUCKET, KEY, OTHER_KEY = "bucket", "reports/report.pdf", "reports/other.pdf"
A_SECRET_PATH = "s3/connection-a"
# The secret of every connection saved without another passwordPath.
SHARED_SECRET_PATH = "s3/shared"
ONTOLOGY = Path(__file__).parents[2] / "GraphDB" / "graph_model" / "SINDITKG.ttl"

# Modules imported fresh here, and restored afterwards.
_FRESH = (
    "sindit.api.api",
    "sindit.api.authentication_endpoints",
    "sindit.api.connection_endpoints",
    "sindit.api.kg_endpoints",
    "sindit.connectors.setup_connectors",
    "sindit.dataspace.setup_dataspace",
    "sindit.initialize_authentication",
    "sindit.initialize_kg_connectors",
    "sindit.initialize_vault",
)


class InMemoryKGService:
    """Stands in for GraphDB: runs the connector's SPARQL on an rdflib
    dataset (as in test_dataspace_endpoints.py), with the SINDIT ontology in
    the default graph, so a bulk refresh finds S3 properties as subclasses of
    AbstractAssetProperty."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.dataset = Dataset(default_union=True)
        self.dataset.parse(ONTOLOGY, format="turtle")

    def graph_query(self, query, accept):
        result = self.dataset.query(query)
        if result.type == "CONSTRUCT":
            return result.graph.serialize(format="turtle")
        return result.serialize(format="csv").decode()

    def graph_update(self, update):
        self.dataset.update(update)
        return types.SimpleNamespace(ok=True, content="")


class FakeS3Client:
    """In-memory S3 shared by every connector. ``deleted`` records every
    ``delete_object`` call, with the URI of the connector that made it."""

    objects: set = set()
    deleted: list = []
    # (entered, release): the next key lookup sets ``entered`` and waits for
    # ``release``, to hold an upload check halfway.
    gate = None
    # Buckets whose objects cannot be looked up (403).
    denied: set = set()

    def __init__(self, endpoint_url=None, **_):
        self.endpoint_url = endpoint_url

    def list_buckets(self):
        return {"Buckets": [{"Name": b} for b in {b for b, _ in self.objects}]}

    def create_bucket(self, Bucket):
        return {}

    def head_object(self, Bucket, Key):
        gate, FakeS3Client.gate = FakeS3Client.gate, None
        if gate is not None:
            entered, release = gate
            entered.set()
            release.wait()
        if Bucket in self.denied:
            raise ClientError(
                {"Error": {"Code": "403"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
                "HeadObject",
            )
        if (Bucket, Key) not in self.objects:
            raise ClientError(
                {"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "HeadObject",
            )
        return {}

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        return f"https://s3.invalid/{operation}/{Params['Bucket']}/{Params['Key']}"

    def delete_object(self, Bucket, Key):
        FakeS3Client.deleted.append((self.endpoint_url, Bucket, Key))
        FakeS3Client.objects.discard((Bucket, Key))
        return {}

    def close(self):
        pass


class InlinePool:
    """Runs the work ``setup_connectors`` submits to its thread pool at once,
    so a route's effects are complete when it returns."""

    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("s3_property_retention")
    hashed = CryptContext(schemes=["bcrypt"], deprecated="auto").hash(PASSWORD)
    (tmp / "user.json").write_text(
        json.dumps({USER: {"username": USER, "hashed_password": hashed}})
    )

    stand_in = types.ModuleType("sindit.initialize_kg_connectors")
    stand_in.sindit_kg_connector = SINDITKGConnector(InMemoryKGService())
    saved = {name: sys.modules.pop(name) for name in _FRESH if name in sys.modules}
    missing = object()
    saved_attrs = {}
    for name in _FRESH:
        parent, child = name.rsplit(".", 1)
        package = importlib.import_module(parent)
        saved_attrs[name] = getattr(package, child, missing)

    with pytest.MonkeyPatch.context() as mp:
        # Query files are read relative to the package directory.
        mp.chdir(Path(kg_connector_module.__file__).parents[1])
        mp.setenv("USE_KEYCLOAK", "False")
        mp.setenv("USE_HASHICORP_VAULT", "False")
        mp.setenv("SECRET_KEY", secrets.token_hex(32))
        mp.setenv("USER_PATH", str(tmp / "user.json"))
        mp.setenv("WORKSPACE_PATH", str(tmp / "workspace.json"))
        mp.setenv("FSVAULT_PATH", str(tmp / "vault.properties"))
        mp.setattr(connector_s3, "boto3", types.SimpleNamespace(client=_s3_client))
        # No URL refresh loop and no poller thread: the tests drive both.
        mp.setattr(connector_s3.S3Connector, "update_property", lambda self: None)
        mp.setattr(property_s3.S3UploadPoller, "_start_polling", lambda self: None)
        sys.modules["sindit.initialize_kg_connectors"] = stand_in
        try:
            from sindit.api.api import app
            import sindit.api.connection_endpoints  # noqa: F401 - refresh routes
            import sindit.api.kg_endpoints  # noqa: F401 - node routes
            import sindit.connectors.setup_connectors as setup_connectors
            from sindit.initialize_vault import vault_service

            mp.setattr(setup_connectors, "_connection_pool", InlinePool())
            client = TestClient(app)
            response = client.post(
                "/token", data={"username": USER, "password": PASSWORD}
            )
            assert response.status_code == 200
            yield types.SimpleNamespace(
                client=client,
                headers={"Authorization": f"Bearer {response.json()['access_token']}"},
                connectors=setup_connectors,
                kg=stand_in.sindit_kg_connector,
                kg_service=stand_in.sindit_kg_connector._SINDITKGConnector__kg_service,
                vault=vault_service.get_vault(USER),
                poller=property_s3._upload_poller,
            )
        finally:
            for name in _FRESH:
                sys.modules.pop(name, None)
            sys.modules.update(saved)
            # Imports also bind each module on its parent package; undo that too.
            for name, value in saved_attrs.items():
                parent, child = name.rsplit(".", 1)
                if value is missing:
                    if hasattr(sys.modules[parent], child):
                        delattr(sys.modules[parent], child)
                else:
                    setattr(sys.modules[parent], child, value)


def _registered(registry, uri):
    """The runtime registered for ``uri`` (registries are keyed by workspace
    and URI; these tests use one workspace)."""
    found = [runtime for (_, key), runtime in registry.items() if key == uri]
    assert len(found) <= 1
    return found[0] if found else None


def _polled(poller):
    """The poller's properties by URI (it keys them by workspace and URI)."""
    return {uri: prop for (_, uri), prop in poller._properties.items()}


def _s3_client(service, endpoint_url=None, **kwargs):
    assert service == "s3"
    return FakeS3Client(endpoint_url=endpoint_url)


@pytest.fixture
def fresh(api):
    """An empty knowledge graph and S3, no running connectors and an empty
    upload poller."""

    def reset():
        for connector in list(api.connectors.connections.values()):
            connector.stop(no_update_connection_status=True)
        api.connectors.connections.clear()
        api.connectors.properties.clear()
        api.connectors._orphaned_properties.clear()
        api.poller._properties.clear()
        api.kg_service.reset()
        FakeS3Client.objects.clear()
        FakeS3Client.deleted.clear()
        FakeS3Client.gate = None
        FakeS3Client.denied.clear()
        if api.vault.resolveSecret(A_SECRET_PATH) is not None:
            api.vault.deleteSecret(A_SECRET_PATH)

    reset()
    if api.vault.resolveSecret(SHARED_SECRET_PATH) is None:
        api.vault.storeSecret(SHARED_SECRET_PATH, secrets.token_hex(16))
    yield api
    reset()


def _post(api, path, body=None, **params):
    response = api.client.post(path, json=body, params=params, headers=api.headers)
    assert response.status_code == 200, response.text
    return response.json()


def _save_connection(api, uri, **fields):
    body = {"uri": uri, "type": "s3", "host": f"{uri[-1]}.s3.invalid", "port": 9000}
    credentials = {"username": "access-id", "passwordPath": SHARED_SECRET_PATH}
    _post(api, "/kg/connection", {**body, **credentials, **fields})
    connector = _registered(api.connectors.connections, uri)
    assert connector.client is not None  # started with the fake client
    return connector


def _property_body(connection_uri, description="first", key=KEY):
    return {
        "uri": PROPERTY,
        "label": "report",
        "propertyDescription": description,
        "bucket": BUCKET,
        "key": key,
        "propertyConnection": {"uri": connection_uri},
    }


def _save_property(api, connection_uri, description="first", key=KEY, **params):
    _post(
        api,
        "/kg/s3_object",
        _property_body(connection_uri, description, key),
        **params,
    )
    return _registered(api.connectors.properties, PROPERTY)


def _delete(api, node_uri):
    response = api.client.delete(
        "/kg/node", params={"node_uri": node_uri}, headers=api.headers
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"result": True}


def _stored_node(api):
    response = api.client.get(
        "/kg/node", params={"node_uri": PROPERTY}, headers=api.headers
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def stored(fresh):
    """Connection A running, the object in the bucket, and the S3 property
    attached to A in download mode."""
    api = fresh
    FakeS3Client.objects.add((BUCKET, KEY))
    api.connection_a = _save_connection(api, CONNECTION_A)
    api.prop = _save_property(api, CONNECTION_A)
    assert api.prop.connector is api.connection_a
    assert api.prop.value.startswith("https://s3.invalid/get_object/")
    return api


def _object_kept():
    assert FakeS3Client.deleted == []
    assert (BUCKET, KEY) in FakeS3Client.objects


# ------------------------------------------------------------------- BE-17


def test_resaving_an_s3_property_keeps_the_object(stored):
    api = stored

    new = _save_property(api, CONNECTION_A, description="edited", overwrite=True)

    _object_kept()
    assert new is not api.prop
    assert new.connector is api.connection_a
    assert api.connection_a._observers == {PROPERTY: new}


def test_refreshing_a_property_with_replace_keeps_the_object(stored):
    api = stored

    _post(api, "/property/refresh", property_uri=PROPERTY, replace="true")

    _object_kept()
    new = _registered(api.connectors.properties, PROPERTY)
    assert new is not api.prop and new.connector is api.connection_a


def test_bulk_refresh_with_replace_keeps_the_object(stored):
    api = stored

    _post(api, "/connections/refresh", replace="true")

    _object_kept()
    new = _registered(api.connectors.properties, PROPERTY)
    assert new is not api.prop
    assert new.connector is _registered(api.connectors.connections, CONNECTION_A)


def test_refreshing_after_a_connection_change_keeps_the_object(fresh):
    """!10 finding 17: the property moves from A to B in the knowledge graph
    while it is attached to A; A's rebuild then fails (its secret is gone, so
    A is stopped, B2.2) and B's succeeds. The property leaves A and is
    attached to B, as the knowledge graph says, without deleting the object
    through A."""
    api = fresh
    FakeS3Client.objects.add((BUCKET, KEY))
    api.vault.storeSecret(A_SECRET_PATH, secrets.token_hex(16))
    connection_a = _save_connection(api, CONNECTION_A, passwordPath=A_SECRET_PATH)
    _save_connection(api, CONNECTION_B)
    prop = _save_property(api, CONNECTION_A)
    _post(
        api, "/kg/node", {"uri": PROPERTY, "propertyConnection": {"uri": CONNECTION_B}}
    )
    api.vault.deleteSecret(A_SECRET_PATH)

    _post(api, "/connections/refresh", replace="true")

    _object_kept()
    assert _registered(api.connectors.connections, CONNECTION_A) is None
    assert connection_a.retired
    assert PROPERTY not in connection_a._observers
    new = _registered(api.connectors.properties, PROPERTY)
    assert new is not prop
    assert new.connector is _registered(api.connectors.connections, CONNECTION_B)


def test_changing_the_bucket_with_a_node_update_takes_effect(stored):
    """BE-18 (B3.3): ``POST /kg/node`` changes the property's bucket; the
    running property is rebuilt for the new bucket, on the same connection,
    and its URL points there. The object in the old bucket is kept."""
    api = stored
    FakeS3Client.objects.add(("other-bucket", KEY))

    _post(api, "/kg/node", {"uri": PROPERTY, "bucket": "other-bucket"})

    new = _registered(api.connectors.properties, PROPERTY)
    assert new is not api.prop and new.bucket == "other-bucket"
    assert new.connector is api.connection_a
    assert api.connection_a._observers == {PROPERTY: new}
    assert "/other-bucket/" in new.value
    assert "/other-bucket/" in _stored_node(api)["propertyValue"]
    _object_kept()


def test_a_bucket_change_whose_lookup_fails_clears_the_old_url(stored):
    """BE-18 (B3.3): the new bucket's object cannot be looked up; the node
    no longer offers the URL of the old object. That object is kept."""
    api = stored
    FakeS3Client.denied.add("denied-bucket")

    _post(api, "/kg/node", {"uri": PROPERTY, "bucket": "denied-bucket"})

    node = _stored_node(api)
    assert node.get("propertyValue") is None
    assert node.get("urlMode") is None
    assert _registered(api.connectors.properties, PROPERTY).bucket == "denied-bucket"
    _object_kept()


def test_the_old_url_is_cleared_in_the_update_that_changes_the_bucket(fresh):
    """BE-18 (B3.3): the new bucket and the removal of the old URL are one
    graph update, so no reader sees the new bucket with the old URL, and a
    failed update leaves both as they were."""
    api = fresh
    kg = api.kg.for_graph(EX + "graph")
    kg.save_node(
        S3ObjectProperty(
            uri=PROPERTY,
            bucket=BUCKET,
            key=KEY,
            propertyValue="https://s3.invalid/old",
            urlMode="download",
        )
    )
    clear = {
        S3ObjectProperty: (
            {"bucket", "key", "propertyConnection"},
            {"propertyValue", "propertyValueTimestamp", "urlMode"},
        )
    }
    updates = []
    real_update = api.kg_service.graph_update
    with mock.patch.object(
        api.kg_service,
        "graph_update",
        side_effect=lambda q: updates.append(q) or real_update(q),
    ):
        changed = set()
        kg.update_node(
            {"uri": PROPERTY, "bucket": "other", "label": "same"},
            changed_keys=changed,
            clear_when_changed=clear,
        )

    assert len(updates) == 1
    assert "bucket" in changed
    node = kg.load_node_by_uri(PROPERTY)
    assert str(node.bucket) == "other"
    assert node.propertyValue is None and node.urlMode is None

    kg.update_node({"uri": PROPERTY, "propertyValue": "https://s3.invalid/new"})
    kg.update_node({"uri": PROPERTY, "bucket": "other"}, clear_when_changed=clear)
    assert str(kg.load_node_by_uri(PROPERTY).propertyValue) == (
        "https://s3.invalid/new"
    )


def _url_writer(api, kg, url):
    """Runs ``graph_update`` after writing ``url`` as the property's value,
    as the S3 refresher may between the PATCH's read and its write."""
    real_update = api.kg_service.graph_update

    def update(query):
        api.kg_service.graph_update = real_update  # once
        kg.update_node({"uri": PROPERTY, "propertyValue": url})
        return real_update(query)

    return update


def test_a_url_written_before_the_bucket_change_lands_is_cleared(fresh):
    """BE-18 (B3.3): a URL for the old object published between the PATCH's
    read and its write is deleted too, and a PATCH that sends the old URL
    with the new bucket does not store it again."""
    api = fresh
    kg = api.kg.for_graph(EX + "graph")
    kg.save_node(S3ObjectProperty(uri=PROPERTY, bucket=BUCKET, key=KEY))
    clear = {
        S3ObjectProperty: (
            {"bucket"},
            {"propertyValue", "propertyValueTimestamp", "urlMode"},
        )
    }

    with mock.patch.object(
        api.kg_service, "graph_update", _url_writer(api, kg, "https://s3.invalid/late")
    ):
        kg.update_node({"uri": PROPERTY, "bucket": "other"}, clear_when_changed=clear)
    assert kg.load_node_by_uri(PROPERTY).propertyValue is None

    kg.update_node(
        {"uri": PROPERTY, "bucket": "third", "propertyValue": "https://s3.invalid/old"},
        clear_when_changed=clear,
    )
    node = kg.load_node_by_uri(PROPERTY)
    assert str(node.bucket) == "third" and node.propertyValue is None


def test_a_descriptive_node_update_keeps_the_running_property(stored):
    """BE-18 (B3.3): changing only the label and description does not rebuild
    the running property."""
    api = stored

    _post(
        api,
        "/kg/node",
        {"uri": PROPERTY, "label": "renamed", "propertyDescription": "edited"},
    )

    assert _registered(api.connectors.properties, PROPERTY) is api.prop
    assert _stored_node(api)["propertyDescription"] == "edited"


def test_deleting_the_property_node_keeps_the_object(stored):
    """Deleting the property removes the reference, not the file (there is
    no option to delete the file through SINDIT)."""
    api = stored

    _delete(api, PROPERTY)

    _object_kept()
    assert _registered(api.connectors.properties, PROPERTY) is None
    assert api.connection_a._observers == {}


def test_deleting_the_connection_then_the_property_stops_polling(fresh):
    """Removing a connection cleans up its properties (nothing is deleted
    in S3), so a property waiting for an upload is no longer polled, also
    when the property node is deleted afterwards."""
    api = fresh
    _save_connection(api, CONNECTION_A)
    _save_property(api, CONNECTION_A)
    assert PROPERTY in _polled(api.poller)

    _delete(api, CONNECTION_A)
    assert _polled(api.poller) == {}

    _delete(api, PROPERTY)
    assert _registered(api.connectors.properties, PROPERTY) is None
    assert _polled(api.poller) == {}
    assert FakeS3Client.deleted == []


def test_cleanup_never_deletes_the_object():
    connector = mock.Mock()
    prop = property_s3.S3Property(uri=PROPERTY, bucket=BUCKET, key=KEY)
    prop.connector = connector

    prop.cleanup()

    connector.delete_object.assert_not_called()
    assert connector.mock_calls == []


# ------------------------------------------------------------------- BE-46


def test_resaved_property_waiting_for_an_upload_stays_registered(fresh):
    """No object yet, so the property waits for an upload. After a re-save
    the poller must watch the new instance, also once the old one is
    garbage-collected."""
    api = fresh
    _save_connection(api, CONNECTION_A)
    old = _save_property(api, CONNECTION_A)
    assert old.value.startswith("https://s3.invalid/put_object/")
    assert _polled(api.poller) == {PROPERTY: old}

    new = _save_property(api, CONNECTION_A, description="edited", overwrite=True)
    del old
    gc.collect()

    assert _polled(api.poller) == {PROPERTY: new}

    FakeS3Client.objects.add((BUCKET, KEY))  # the user uploads the file
    api.poller._check_uploads()

    assert new.value.startswith("https://s3.invalid/get_object/")
    assert _polled(api.poller) == {}


def test_unregistering_a_stale_instance_keeps_the_registered_one():
    poller = property_s3.S3UploadPoller()
    old = property_s3.S3Property(uri=PROPERTY, bucket=BUCKET, key=KEY)
    new = property_s3.S3Property(uri=PROPERTY, bucket=BUCKET, key=KEY)
    with mock.patch.object(property_s3.S3UploadPoller, "_start_polling"):
        poller.register(new)
    try:
        poller.unregister(old)
        assert poller._properties.get((None, PROPERTY)) is new

        old.cleanup()
        del old
        gc.collect()
        assert poller._properties.get((None, PROPERTY)) is new

        poller.unregister(new)
        assert (None, PROPERTY) not in poller._properties
    finally:
        poller._properties.pop((None, PROPERTY), None)


def test_the_same_property_uri_in_two_workspaces_is_polled_for_both():
    """BE-12: Alice's and Bob's properties with the same URI both wait for an
    upload; registering Bob's does not drop Alice's, and unregistering one
    keeps the other."""
    poller = property_s3.S3UploadPoller()
    graphs = ("http://example.org/ws/alice", "http://example.org/ws/bob")
    alice, bob = (
        property_s3.S3Property(
            uri=PROPERTY,
            bucket=BUCKET,
            key=KEY,
            kg_connector=mock.Mock(**{"get_graph_uri.return_value": graph}),
        )
        for graph in graphs
    )
    with mock.patch.object(property_s3.S3UploadPoller, "_start_polling"):
        poller.register(alice)
        poller.register(bob)
    try:
        assert poller._properties == {
            (graphs[0], PROPERTY): alice,
            (graphs[1], PROPERTY): bob,
        }
        poller.unregister(alice)
        assert poller._properties == {(graphs[1], PROPERTY): bob}
    finally:
        for graph in graphs:
            poller._properties.pop((graph, PROPERTY), None)


def test_a_check_finishing_after_a_resave_does_not_overwrite_the_new_url(fresh):
    """The poller is checking the old key when the property is re-saved with
    another key. The old instance must not publish its download URL over
    the replacement's upload URL when its check finishes."""
    api = fresh
    _save_connection(api, CONNECTION_A)
    _save_property(api, CONNECTION_A)  # waits for KEY
    FakeS3Client.objects.add((BUCKET, KEY))  # KEY's upload arrives
    entered, release = threading.Event(), threading.Event()
    FakeS3Client.gate = (entered, release)
    check = threading.Thread(target=api.poller._check_uploads)
    check.start()
    try:
        assert entered.wait(5)  # the poller is checking KEY
        new = _save_property(api, CONNECTION_A, key=OTHER_KEY, overwrite=True)
    finally:
        release.set()
        check.join(5)
    assert not check.is_alive()

    node = _stored_node(api)
    assert node["key"] == OTHER_KEY
    assert (
        node["propertyValue"] == f"https://s3.invalid/put_object/{BUCKET}/{OTHER_KEY}"
    )
    assert node["urlMode"] == "upload"
    assert _polled(api.poller) == {PROPERTY: new}


@pytest.mark.parametrize("replacement_starts", [True, False])
def test_a_url_written_during_a_resave_lands_only_on_its_own_object(
    fresh, monkeypatch, replacement_starts
):
    """The poller is storing the old key's download URL when a re-save
    stores another key (the route saves the node before it replaces the
    property). The old URL must neither put the old key back nor land on
    the new key: the node ends with the new key and, if the replacement
    starts, its upload URL, otherwise no URL at all (its connection's
    secret is missing, so no replacement is built)."""
    api = fresh
    _save_connection(api, CONNECTION_A)
    _save_property(api, CONNECTION_A)  # waits for KEY
    FakeS3Client.objects.add((BUCKET, KEY))  # KEY's upload arrives
    connection = CONNECTION_A
    if not replacement_starts:
        connection = EX + "connection-without-secret"
        body = {"uri": connection, "type": "s3", "host": "c.s3.invalid", "port": 9000}
        _post(api, "/kg/connection", {**body, "passwordPath": A_SECRET_PATH})
        assert _registered(api.connectors.connections, connection) is None

    poller_in_kg, resaved, release = (threading.Event() for _ in range(3))
    check = threading.Thread(target=api.poller._check_uploads)

    def hold_poller(name, reads):
        # On the class: the property and the route use connectors bound to
        # the workspace (BE-01), not the shared one.
        real = getattr(SINDITKGConnector, name)

        def call(self, *args, **kwargs):
            if threading.current_thread() is not check or poller_in_kg.is_set():
                result = real(self, *args, **kwargs)
                node = args[0] if args else None
                if name == "save_node" and getattr(node, "key", None) == OTHER_KEY:
                    resaved.set()
                return result
            if reads:  # hold the poller after it read the node
                result = real(self, *args, **kwargs)
                poller_in_kg.set()
                release.wait()
                return result
            poller_in_kg.set()  # hold the poller before it writes
            release.wait()
            return real(self, *args, **kwargs)

        monkeypatch.setattr(SINDITKGConnector, name, call)

    hold_poller("load_node_by_uri", reads=True)
    for write in ("save_node", "update_node", "update_node_if_matches"):
        if hasattr(SINDITKGConnector, write):  # update_node_if_matches is new
            hold_poller(write, reads=False)
    resave = threading.Thread(
        target=_post,
        args=(api, "/kg/s3_object", _property_body(connection, key=OTHER_KEY)),
        kwargs={"overwrite": True},
    )
    check.start()
    try:
        assert poller_in_kg.wait(5)  # the poller is storing KEY's URL
        resave.start()
        assert resaved.wait(5)  # the re-save stored OTHER_KEY
    finally:
        release.set()
        check.join(5)
        if resave.ident is not None:
            resave.join(5)
    assert not check.is_alive() and not resave.is_alive()
    monkeypatch.undo()

    node = _stored_node(api)
    assert node["key"] == OTHER_KEY
    assert node["propertyConnection"]["uri"] == connection
    if replacement_starts:
        new = _registered(api.connectors.properties, PROPERTY)
        assert new.key == OTHER_KEY
        url = f"https://s3.invalid/put_object/{BUCKET}/{OTHER_KEY}"
        assert node["propertyValue"] == url
        assert node["urlMode"] == "upload"
        assert _polled(api.poller) == {PROPERTY: new}
    else:
        assert _registered(api.connectors.properties, PROPERTY) is None
        assert node.get("propertyValue") is None
        assert node.get("urlMode") is None
        assert _polled(api.poller) == {}


@pytest.mark.parametrize("changed", [None, "bucket", "key", "connection"])
def test_a_url_is_stored_only_on_a_node_with_the_same_object(fresh, changed):
    """A property stores its URL only if the stored node still has its
    bucket, key and connection; a node that differs in any one of them is
    left as it is."""
    kg = fresh.kg.for_graph(EX + "url-guard")
    kg.save_node(
        S3ObjectProperty(
            uri=PROPERTY,
            bucket=BUCKET,
            key=KEY,
            propertyConnection=URIRefNode(uri=CONNECTION_A),
        )
    )
    prop = property_s3.S3Property(
        uri=PROPERTY,
        bucket="other-bucket" if changed == "bucket" else BUCKET,
        key=OTHER_KEY if changed == "key" else KEY,
        kg_connector=kg,
    )
    connection = CONNECTION_B if changed == "connection" else CONNECTION_A
    prop.connector = types.SimpleNamespace(uri=connection)
    url = f"https://s3.invalid/get_object/{prop.bucket}/{prop.key}"

    prop._publish(url, "download")

    node = kg.load_node_by_uri(PROPERTY)
    assert (str(node.bucket), str(node.key)) == (BUCKET, KEY)
    assert str(node.propertyConnection.uri) == CONNECTION_A
    if changed is None:
        assert str(node.propertyValue) == url
        assert str(node.urlMode) == "download"
        assert node.propertyValueTimestamp is not None
    else:
        assert node.propertyValue is None
        assert node.urlMode is None
        assert node.propertyValueTimestamp is None


class PendingUpload:
    """A property waiting for an upload, as the poller sees it. Its check
    can be held at ``gate``."""

    def __init__(self, gate=None):
        self.uri, self.bucket, self.key = PROPERTY, BUCKET, KEY
        self.connector = object()
        self.create_download_url = True
        self.gate = gate
        self.uploaded = False
        self.checking = threading.Event()
        self.noticed = threading.Event()

    def _key_exists(self, connector):
        self.checking.set()
        if self.gate is not None:
            self.gate.wait(5)
        return self.uploaded

    def _generate_download_url(self, connector):
        self.noticed.set()


def test_a_replacement_registered_while_the_worker_stops_is_polled(monkeypatch):
    """The only pending property is replaced while the worker checks it: the
    registry runs empty, so the worker is told to stop. The replacement must
    still be polled (by a new worker) without anyone calling the check."""
    poller = property_s3._upload_poller
    monkeypatch.setattr(property_s3.S3UploadPoller, "_start_polling", _START_POLLING)
    monkeypatch.setattr(poller, "_poll_interval", 0.05)
    gate = threading.Event()
    old, new = PendingUpload(gate), PendingUpload()
    workers = []
    try:
        poller.register(old)
        workers.append(poller._thread)
        assert old.checking.wait(5)  # the worker is inside old's check
        poller.unregister(old)  # nothing left: the worker is told to stop
        poller.register(new)
        workers.append(poller._thread)
        new.uploaded = True
        gate.set()  # the old worker finishes its check

        assert new.noticed.wait(5)
        # Noticing the upload empties the registry, so both workers stop.
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()
        assert workers[0] is not workers[1]
        assert not new.create_download_url
        assert poller._properties == {}
    finally:
        gate.set()
        with poller._lock:
            poller._properties.clear()
            poller._stop_event.set()
        for worker in workers:
            worker.join(5)
