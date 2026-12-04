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
import types
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from passlib.context import CryptContext
from rdflib import Dataset

import sindit.connectors.connector_s3 as connector_s3
import sindit.connectors.property_s3 as property_s3
import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

USER = "alice"
PASSWORD = "only-for-this-test"
EX = "http://example.org/test#"
CONNECTION_A, CONNECTION_B = EX + "connection-a", EX + "connection-b"
PROPERTY = EX + "s3-property"
BUCKET, KEY = "bucket", "reports/report.pdf"
A_SECRET_PATH = "s3/connection-a"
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

    def __init__(self, endpoint_url=None, **_):
        self.endpoint_url = endpoint_url

    def list_buckets(self):
        return {"Buckets": [{"Name": b} for b in {b for b, _ in self.objects}]}

    def create_bucket(self, Bucket):
        return {}

    def list_objects_v2(self, Bucket):
        keys = [{"Key": k} for b, k in sorted(self.objects) if b == Bucket]
        return {"Contents": keys} if keys else {}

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
        api.poller._properties.clear()
        api.kg_service.reset()
        FakeS3Client.objects.clear()
        FakeS3Client.deleted.clear()
        if api.vault.resolveSecret(A_SECRET_PATH) is not None:
            api.vault.deleteSecret(A_SECRET_PATH)

    reset()
    yield api
    reset()


def _post(api, path, body=None, **params):
    response = api.client.post(path, json=body, params=params, headers=api.headers)
    assert response.status_code == 200, response.text
    return response.json()


def _save_connection(api, uri, **fields):
    body = {"uri": uri, "type": "s3", "host": f"{uri[-1]}.s3.invalid", "port": 9000}
    _post(api, "/kg/connection", {**body, "username": "access-id", **fields})
    connector = api.connectors.connections[uri]
    assert connector.client is not None  # started with the fake client
    return connector


def _save_property(api, connection_uri, description="first"):
    _post(
        api,
        "/kg/s3_object",
        {
            "uri": PROPERTY,
            "label": "report",
            "propertyDescription": description,
            "bucket": BUCKET,
            "key": KEY,
            "propertyConnection": {"uri": connection_uri},
        },
    )
    return api.connectors.properties[PROPERTY]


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

    new = _save_property(api, CONNECTION_A, description="edited")

    _object_kept()
    assert new is not api.prop
    assert new.connector is api.connection_a
    assert api.connection_a._observers == {PROPERTY: new}


def test_refreshing_a_property_with_replace_keeps_the_object(stored):
    api = stored

    _post(api, "/property/refresh", property_uri=PROPERTY, replace="true")

    _object_kept()
    new = api.connectors.properties[PROPERTY]
    assert new is not api.prop and new.connector is api.connection_a


def test_bulk_refresh_with_replace_keeps_the_object(stored):
    api = stored

    _post(api, "/connections/refresh", replace="true")

    _object_kept()
    new = api.connectors.properties[PROPERTY]
    assert new is not api.prop
    assert new.connector is api.connectors.connections[CONNECTION_A]


def test_refreshing_after_a_connection_change_keeps_the_object(fresh):
    """!10 finding 17: the property moves from A to B in the knowledge graph
    while it is attached to A; A's rebuild then fails (its secret is gone, so
    A keeps running, decision 21) and B's succeeds. The refresh detaches the
    property from A and attaches it to B, as the knowledge graph says, without
    deleting the object through A."""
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
    assert api.connectors.connections[CONNECTION_A] is connection_a  # not rebuilt
    assert PROPERTY not in connection_a._observers
    new = api.connectors.properties[PROPERTY]
    assert new is not prop
    assert new.connector is api.connectors.connections[CONNECTION_B]


def test_deleting_the_property_node_keeps_the_object(stored):
    """Deleting the property removes the reference, not the file (there is
    no option to delete the file through SINDIT)."""
    api = stored

    response = api.client.delete(
        "/kg/node", params={"node_uri": PROPERTY}, headers=api.headers
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"result": True}
    _object_kept()
    assert PROPERTY not in api.connectors.properties
    assert api.connection_a._observers == {}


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
    assert api.poller._properties == {PROPERTY: old}

    new = _save_property(api, CONNECTION_A, description="edited")
    del old
    gc.collect()

    assert api.poller._properties == {PROPERTY: new}

    FakeS3Client.objects.add((BUCKET, KEY))  # the user uploads the file
    api.poller._check_uploads()

    assert new.value.startswith("https://s3.invalid/get_object/")
    assert api.poller._properties == {}


def test_unregistering_a_stale_instance_keeps_the_registered_one():
    poller = property_s3.S3UploadPoller()
    old = property_s3.S3Property(uri=PROPERTY, bucket=BUCKET, key=KEY)
    new = property_s3.S3Property(uri=PROPERTY, bucket=BUCKET, key=KEY)
    with mock.patch.object(property_s3.S3UploadPoller, "_start_polling"):
        poller.register(new)
    try:
        poller.unregister(old)
        assert poller._properties.get(PROPERTY) is new

        old.cleanup()
        del old
        gc.collect()
        assert poller._properties.get(PROPERTY) is new

        poller.unregister(new)
        assert PROPERTY not in poller._properties
    finally:
        poller._properties.pop(PROPERTY, None)
