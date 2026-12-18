"""The workspace is carried explicitly, not read from the shared KG connector
(BE-01, decision 1 = (a); B2.0 spike).

Before this change every authenticated request pointed the one shared
``SINDITKGConnector`` at the caller's workspace graph, and every query read
that graph when it ran. So:
- ``GET /kg/node`` read whichever workspace the last request had selected: two
  users reading the same node URI at the same time could both get one user's
  node;
- an MQTT property wrote each message's value through the shared connector,
  into the workspace of whoever had made the last request, not the workspace
  the property belongs to.

Now the login dependency also gives a request-scoped ``RequestWorkspace``
whose ``kg`` is bound to the caller's graph (``SINDITKGConnector.for_graph``),
``GET /kg/node`` reads through it, and a property created by
``POST /kg/streaming_property`` keeps the bound connector of the request that
created it, as does a connection it starts (status writes, failed start).
Since B2.1a every route that reads or writes a workspace does so through
``workspace.kg`` and passes it to what it calls or queues (the ``/kg/stream``
generator, AI invokers); before, they used the shared connector, whose graph
another user's request could have selected in the meantime. Since B2.1b the
shared connector is a root without a workspace graph: no login selects one,
a workspace query on it raises, the setup functions require the workspace's
connector, and every background writer (connector status, property values,
AI invokers) keeps writing to its own workspace while another user switches
workspace.

The routes are tested over HTTP without GraphDB or an MQTT broker, as in
test_dataspace_endpoints.py: the API modules are imported against a stand-in
``sindit.initialize_kg_connectors`` whose ``SINDITKGConnector`` runs its SPARQL
on an in-memory rdflib dataset (named graphs kept apart, as in GraphDB); the
paho client is replaced by a fake, and a message is delivered by calling the
connector's ``on_message`` callback, as paho's network thread does.
"""

import asyncio
import contextlib
import importlib
import inspect
import json
import logging
import secrets
import sys
import threading
import time
import types
import typing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import pytest
import requests
from fastapi.testclient import TestClient
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode
from passlib.context import CryptContext
from rdflib import RDFS, Dataset, URIRef
from rdflib import Literal as RDFLiteral

import sindit.connectors.connector_mqtt as connector_mqtt
from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
    GraphDBQueryError,
)
import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.knowledge_graph.ai_inference_model import AIInferenceProperty
from sindit.knowledge_graph.graph_model import (
    GRAPH_MODEL,
    SINDITKG,
    AbstractAsset,
    AbstractAssetProperty,
    Connection,
    DatabaseProperty,
    File,
    NodeURIClassMapping,
    PropertyCollection,
    S3ObjectProperty,
    StreamingProperty,
    TimeseriesProperty,
)
from sindit.knowledge_graph.kg_connector import NoWorkspaceGraph, SINDITKGConnector
from sindit.knowledge_graph.relationship_model import (
    AbstractRelationship,
    ConnectedToRelationship,
)
from sindit.util.datetime_util import get_current_local_time
from sindit.util.log import account_ref, node_ref
from sindit.util.runtime_registry import Tickets

PASSWORD = "only-for-this-test"
USERS = ("alice", "bob")
EX = "http://example.org/test#"
NODE = EX + "same-node"
CONNECTION = EX + "mqtt-connection"
PROPERTY = EX + "temperature"
TOPIC = "factory/line-1/temperature"
RELATIONSHIP = EX + "same-relationship"
DEPLOYMENT = EX + "same-deployment"
PREDICTION = EX + "same-prediction"
NEW = EX + "new-node"
SAMM_EXTENDS = URIRef("urn:samm:org.eclipse.esmf.samm:meta-model:2.1.0#extends")
# Two requests that never meet within this time count as not concurrent.
MEET_TIMEOUT = 5

# Modules imported fresh here, and restored afterwards.
_FRESH = (
    "sindit.ai_inference.setup_ai_inference",
    "sindit.api.ai_deployment_endpoints",
    "sindit.api.ai_inference_endpoints",
    "sindit.api.api",
    "sindit.api.authentication_endpoints",
    "sindit.api.connection_endpoints",
    "sindit.api.health_endpoints",
    "sindit.api.kg_endpoints",
    "sindit.api.kg_relationship_endpoints",
    "sindit.api.workspace_endpoints",
    "sindit.connectors.setup_connectors",
    "sindit.dataspace.setup_dataspace",
    "sindit.initialize_authentication",
    "sindit.initialize_kg_connectors",
    "sindit.initialize_vault",
)


class InMemoryKGService:
    """Stands in for GraphDB: runs the connector's SPARQL on an rdflib
    dataset (as in test_dataspace_endpoints.py). When ``meet`` is set, each
    read waits there until another read arrives, so two requests' queries are
    in flight at the same time."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.dataset = Dataset(default_union=True)
        self.meet = None

    def graph_query(self, query, accept):
        meet = self.meet
        if meet is not None:
            meet.wait(timeout=MEET_TIMEOUT)
        with self.lock:
            result = self.dataset.query(query)
            if result.type == "CONSTRUCT":
                return result.graph.serialize(format="turtle")
            return result.serialize(format="csv").decode()

    def graph_update(self, update):
        with self.lock:
            self.dataset.update(update)
        return types.SimpleNamespace(ok=True, content="")


class FakeMQTTClient:
    """Stands in for ``paho.mqtt.client.Client``: connects to nothing and
    records subscriptions. With ``unreachable`` set, connecting fails as with
    a broker that cannot be reached."""

    unreachable = False

    def __init__(self, *args, **kwargs):
        self.subscribed = []

    def username_pw_set(self, username, password):
        pass

    def connect(self, host, port, keepalive):
        if FakeMQTTClient.unreachable:
            raise ConnectionRefusedError("broker unreachable")

    def loop_forever(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def subscribe(self, topic):
        if not topic:
            raise ValueError("Invalid topic.")  # as paho does
        self.subscribed.append(topic)

    def unsubscribe(self, topic):
        self.subscribed = [t for t in self.subscribed if t != topic]


def _broker_answers(client):
    """A network loop that delivers the broker's acceptance, as paho's
    does once the broker has answered."""
    client.on_connect(client, None, None, 0, None)


class QueuedPool:
    """Keeps the work ``setup_connectors`` submits until ``drain`` runs it, as
    the real pool's threads do after the route has returned."""

    def __init__(self):
        self.queued = []

    def submit(self, fn, *args, **kwargs):
        self.queued.append((fn, args, kwargs))

    def drain(self):
        queued, self.queued = self.queued, []
        for fn, args, kwargs in queued:
            fn(*args, **kwargs)


class InlinePool:
    """Runs the work ``setup_connectors`` submits to its thread pool at once,
    so a route's effects are complete when it returns."""

    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("workspace_isolation")
    hashed = CryptContext(schemes=["bcrypt"], deprecated="auto").hash(PASSWORD)
    (tmp / "user.json").write_text(
        json.dumps({u: {"username": u, "hashed_password": hashed} for u in USERS})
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
        mp.setenv("USE_KEYCLOAK", "False")
        mp.setenv("USE_HASHICORP_VAULT", "False")
        mp.setenv("SECRET_KEY", secrets.token_hex(32))
        mp.setenv("USER_PATH", str(tmp / "user.json"))
        mp.setenv("WORKSPACE_PATH", str(tmp / "workspace.json"))
        mp.setenv("FSVAULT_PATH", str(tmp / "vault.properties"))
        # The defaults (B5.2), whatever the shell running the tests sets.
        mp.delenv("CORS_ALLOWED_ORIGINS", raising=False)
        mp.delenv("TRUSTED_PROXIES", raising=False)
        mp.setattr(connector_mqtt.mqtt, "Client", FakeMQTTClient)
        sys.modules["sindit.initialize_kg_connectors"] = stand_in
        try:
            from sindit.api.api import app
            import sindit.api.authentication_endpoints  # noqa: F401 - /users/me/
            import sindit.api.connection_endpoints  # noqa: F401 - refresh routes
            import sindit.api.ai_deployment_endpoints  # noqa: F401 - AI routes
            import sindit.api.ai_inference_endpoints as ai_inference_endpoints
            import sindit.api.kg_endpoints as kg_endpoints
            import sindit.api.kg_relationship_endpoints  # noqa: F401
            import sindit.api.workspace_endpoints  # noqa: F401 - POST /ws/switch
            import sindit.connectors.setup_connectors as setup_connectors
            from sindit.authentication.models import User
            from sindit.initialize_authentication import workspaceService

            mp.setattr(setup_connectors, "_connection_pool", InlinePool())
            client = TestClient(app)
            tokens, workspaces = {}, {}
            for user in USERS:
                response = client.post(
                    "/token", data={"username": user, "password": PASSWORD}
                )
                assert response.status_code == 200
                tokens[user] = response.json()["access_token"]
                workspace = workspaceService.get_current_workspace(User(username=user))
                workspaces[user] = str(workspace.uri).strip()
            assert workspaces["alice"] != workspaces["bob"]

            yield types.SimpleNamespace(
                app=app,
                client=client,
                connectors=setup_connectors,
                kg_endpoints=kg_endpoints,
                ai_endpoints=ai_inference_endpoints,
                kg=stand_in.sindit_kg_connector,
                kg_service=stand_in.sindit_kg_connector._SINDITKGConnector__kg_service,
                tokens=tokens,
                workspaces=workspaces,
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


@pytest.fixture
def unordered_writes(monkeypatch):
    """Write routes of one workspace may overlap, as without
    ``one_write_per_workspace``: for tests of the runtime registries' own
    ordering (tickets), which also orders refreshes and queued starts that
    take no route lock."""
    from sindit.api import workspace_writes

    monkeypatch.setattr(
        workspace_writes,
        "workspace_write_lock",
        lambda uri: workspace_writes.WorkspaceWriteLock(),
    )


@pytest.fixture
def fresh(api):
    """An empty knowledge graph and no running connectors."""

    def reset():
        for connector in list(api.connectors.connections.values()):
            connector.stop(no_update_connection_status=True)
        api.connectors.connections.clear()
        api.connectors.properties.clear()
        api.connectors._orphaned_properties.clear()
        api.connectors._property_updates.clear()
        api.connectors._connection_updates.clear()
        api.kg_service.reset()
        FakeMQTTClient.unreachable = False
        # A refresh whose queued work a test never ran counts as running.
        sys.modules["sindit.api.connection_endpoints"]._refreshes_running.clear()

    reset()
    yield api
    reset()


def _auth(api, user):
    return {"Authorization": f"Bearer {api.tokens[user]}"}


def _key(api, user, uri):
    """The registry key of ``uri`` in ``user``'s workspace (B2.2)."""
    return (api.workspaces[user], uri)


def _in_graph(api, user):
    """A connector that reads and writes ``user``'s workspace graph only."""
    return api.kg.for_graph(api.workspaces[user])


def _seed(api):
    """Each user's workspace has nodes with the same URIs as the other's,
    told apart by their texts ("alice's ...", "bob's ...")."""
    # The part of the SINDIT ontology the relationship queries rely on (in
    # GraphDB it is preloaded).
    api.kg_service.dataset.add(
        (
            URIRef(ConnectedToRelationship.CLASS_URI),
            SAMM_EXTENDS,
            URIRef(AbstractRelationship.CLASS_URI),
        )
    )
    for user in USERS:
        kg = _in_graph(api, user)
        kg.save_node(AbstractAsset(uri=NODE, label=f"{user}'s node"))
        kg.save_node(
            ConnectedToRelationship(
                uri=RELATIONSHIP,
                relationshipDescription=f"{user}'s relationship",
                relationshipSource={"uri": NODE},
                relationshipTarget={"uri": NODE},
            )
        )
        kg.save_node(
            AIModelDeployment(
                uri=DEPLOYMENT, deploymentDescription=f"{user}'s deployment"
            )
        )
        kg.save_node(AIInferenceProperty(uri=PREDICTION, label=f"{user}'s prediction"))


def _only_users(text, user):
    """``text`` has ``user``'s data and none of the other user's."""
    other = next(u for u in USERS if u != user)
    return f"{user}'s" in text and f"{other}'s" not in text


# Routes that read a workspace, with their query parameters.
READS = {
    "/kg/node": {"node_uri": NODE},
    "/kg/nodes": {},
    "/kg/nodes_by_type": {"type_uri": str(AbstractAsset.CLASS_URI)},
    "/kg/advanced_search_node": {
        "type_uri": str(AbstractAsset.CLASS_URI),
        "attribute": "label",
        "attribute_value": "alice's node",
        "operator": "contains",
    },
    "/kg/relationship_by_node": {"node_uri": NODE},
    "/kg/relationship": {},
    "/ai_deployment/deployment": {"node_uri": DEPLOYMENT},
    "/ai_deployment/deployments": {},
    "/ai_inference/property": {"node_uri": PREDICTION},
    "/ai_inference/properties": {},
}


def _read_params(path, user):
    """The parameters of ``path`` for ``user`` (a search looks for the
    user's own text)."""
    return {
        name: (
            value.replace("alice's", f"{user}'s")
            if name == "attribute_value"
            else value
        )
        for name, value in READS[path].items()
    }


# Reads


@pytest.mark.parametrize("path", READS)
def test_concurrent_reads_of_the_same_uri_each_get_their_own_workspace(fresh, path):
    """Alice and Bob read the same URIs at the same time: both requests'
    queries are in flight together."""
    api = fresh
    _seed(api)

    api.kg_service.meet = threading.Barrier(len(USERS), timeout=MEET_TIMEOUT)

    results, errors = {}, []

    def read(user):
        try:
            response = TestClient(api.app).get(
                path, params=_read_params(path, user), headers=_auth(api, user)
            )
            results[user] = (response.status_code, response.text)
        except Exception as e:  # reported below, with the user
            errors.append((user, e))

    threads = [threading.Thread(target=read, args=(user,)) for user in USERS]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=4 * MEET_TIMEOUT)
    assert not errors, errors
    for user in USERS:
        status, body = results[user]
        assert status == 200, body
        assert _only_users(body, user), (user, body)


def test_a_login_selects_no_graph_on_the_shared_connector(fresh):
    """Alice's request reads her graph through its own connector; the shared
    root connector is left without a workspace graph (BE-01, decision 26)."""
    api = fresh
    for user in USERS:
        _in_graph(api, user).save_node(AbstractAsset(uri=NODE, label=f"{user}'s node"))

    response = api.client.get(
        "/kg/node", params={"node_uri": NODE}, headers=_auth(api, "alice")
    )

    assert response.status_code == 200, response.text
    assert response.json()["label"] == "alice's node"
    with pytest.raises(NoWorkspaceGraph):
        api.kg.get_graph_uri()


def test_the_shared_connector_has_no_workspace_graph(fresh, monkeypatch):
    """A workspace query on the shared root connector raises before anything
    is sent, so a call site that misses its workspace fails loudly instead of
    reading or writing a shared graph; the global queries still run there,
    and no one can give it a graph."""
    api = fresh
    sent = []
    monkeypatch.setattr(
        api.kg_service, "graph_query", lambda q, accept: sent.append(q) or ""
    )
    monkeypatch.setattr(api.kg_service, "graph_update", lambda u: sent.append(u))
    workspace_queries = (
        lambda: api.kg.get_graph_uri(),
        lambda: api.kg.load_node_by_uri(NODE),
        lambda: api.kg.load_nodes_by_class(str(AbstractAsset.CLASS_URI)),
        lambda: api.kg.save_node(AbstractAsset(uri=NODE, label="x")),
        lambda: api.kg.save_node(AbstractAsset(label="no uri")),
        lambda: api.kg.delete_node(NODE),
        lambda: api.kg.set_connection_status(CONNECTION, False),
        lambda: api.kg.get_relationships_by_node(NODE),
    )
    for query in workspace_queries:
        with pytest.raises(NoWorkspaceGraph):
            query()
    assert sent == []
    with pytest.raises(RuntimeError, match="no workspace graph"):
        api.kg.set_graph_uri(api.workspaces["alice"])

    monkeypatch.undo()
    assert isinstance(api.kg.get_node_types(), list)
    assert isinstance(api.kg.get_all_relationship_types(), list)
    assert api.kg.for_graph(api.workspaces["alice"]).get_graph_uri() == (
        api.workspaces["alice"]
    )


# Every function that builds or refreshes a runtime gets the workspace's
# connector: (module, function).
SETUP_FUNCTIONS = (
    [
        ("sindit.connectors.setup_connectors", name)
        for name in (
            "update_property_node",
            "create_property",
            "create_connector",
            "update_connection_node",
            "initialize_connections_and_properties",
            "refresh_connection",
            "refresh_property",
        )
    ]
    + [
        ("sindit.ai_inference.setup_ai_inference", name)
        for name in (
            "update_deployment_invoker",
            "update_inference_property_node",
            "initialize_ai_inference",
            "invoke_and_update",
        )
    ]
    + [
        ("sindit.dataspace.setup_dataspace", name)
        for name in ("update_dataspace_node", "load_dataspaces_for_current_graph")
    ]
)


@pytest.mark.parametrize("module, name", SETUP_FUNCTIONS)
def test_every_setup_function_requires_the_workspace_connector(api, module, name):
    """No default: a caller that gives no workspace fails at the call, not
    later in a background thread (decision 26)."""
    parameter = inspect.signature(getattr(sys.modules[module], name)).parameters[
        "kg_connector"
    ]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def test_a_bound_connector_cannot_be_moved_to_another_graph(api):
    """A connector from ``for_graph`` belongs to one workspace for its whole
    life: a worker holding it cannot be switched by anyone."""
    bound = _in_graph(api, "alice")

    with pytest.raises(RuntimeError, match="bound"):
        bound.set_graph_uri(api.workspaces["bob"])

    assert bound.get_graph_uri() == api.workspaces["alice"]


# MQTT property writes


def _streaming_property(description):
    return {
        "uri": PROPERTY,
        "label": "temperature",
        "propertyDescription": description,
        "streamingTopic": TOPIC,
        "streamingPath": "temperature",
        "propertyConnection": {"uri": CONNECTION},
    }


@pytest.fixture
def bob_switches(api):
    """Switches Bob to another workspace over HTTP (``POST /ws/switch``), as
    he may do between Alice's requests or while her workers run; switches
    him back afterwards."""
    home = api.workspaces["bob"].rsplit("/", 1)[1]
    switched = []

    def switch():
        # Its own client: it may run inside another request's work.
        response = TestClient(api.app).post(
            "/ws/switch",
            params={"workspace_name": "elsewhere"},
            headers=_auth(api, "bob"),
        )
        assert response.status_code == 200, response.text
        assert response.json()["uri"].strip() != api.workspaces["bob"]
        switched.append(True)

    yield switch
    if switched:
        response = api.client.post(
            "/ws/switch", params={"workspace_name": home}, headers=_auth(api, "bob")
        )
        assert response.status_code == 200, response.text


@pytest.fixture
def elsewhere(fresh, monkeypatch):
    """Alice's MQTT connection is stored in her workspace but not running,
    and Bob has a property with the same URI as hers in his workspace. The
    connector pool keeps its work until the test drains it."""
    api = fresh
    _in_graph(api, "alice").save_node(
        Connection(uri=CONNECTION, type="mqtt", host="broker.invalid", port=1883)
    )
    _in_graph(api, "bob").save_node(
        StreamingProperty(**_streaming_property("bob's"), propertyValue="untouched")
    )
    api.pool = QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", api.pool)
    return api


def _post_alices_property(api):
    response = api.client.post(
        "/kg/streaming_property",
        json=_streaming_property("alice's"),
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200, response.text
    api.pool.drain()
    _attempt_ended(api.connectors.connections[_key(api, "alice", CONNECTION)])


def _attempt_ended(connector):
    """The fake broker never answers. Ends the connection attempt without a
    status, as if paho had given up, so another start may run (a start is
    reserved until its handshake has ended, B2.5)."""
    connector._end_handshake()


def _deliver(connector, payload):
    """Deliver an MQTT message as paho's network thread does."""
    message = types.SimpleNamespace(
        topic=TOPIC, payload=json.dumps(payload).encode("utf-8")
    )
    connector._on_message(connector.client, None, message)


def _node(api, user, uri):
    return _in_graph(api, user).load_node_by_uri(uri)


def _in_workspace(api, user, uri):
    graph = api.kg_service.dataset.graph(URIRef(api.workspaces[user]))
    return (URIRef(uri), None, None) in graph


def test_an_mqtt_write_lands_in_the_workspace_the_property_belongs_to(
    elsewhere, bob_switches
):
    """Alice's property is saved, finds its connection and writes its values
    in Alice's workspace after Bob switched workspace; Bob's node with the
    same URI is left alone."""
    api = elsewhere

    _post_alices_property(api)
    bob_switches()

    assert str(_node(api, "alice", PROPERTY).propertyDescription) == "alice's"
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    assert (
        api.connectors.properties[_key(api, "alice", PROPERTY)].connector is connector
    )

    connector._on_connect(connector.client, None, None, 0)
    _deliver(connector, {"temperature": 21.5})

    assert str(_node(api, "alice", PROPERTY).propertyValue) == "21.5"
    assert _node(api, "alice", CONNECTION).isConnected is True
    bob_node = _node(api, "bob", PROPERTY)
    assert str(bob_node.propertyValue) == "untouched"
    assert str(bob_node.propertyDescription) == "bob's"
    assert not _in_workspace(api, "bob", CONNECTION)


def test_a_failed_cold_start_marks_the_connection_in_its_own_workspace(elsewhere):
    """The property starts its connection; the broker cannot be reached, and
    the connection is marked as not connected where it is stored, not copied
    into Bob's workspace."""
    api = elsewhere
    FakeMQTTClient.unreachable = True

    _post_alices_property(api)

    assert _node(api, "alice", CONNECTION).isConnected is False
    assert not _in_workspace(api, "bob", CONNECTION)


def test_the_property_keeps_the_graph_it_was_created_for(elsewhere):
    """The runtime property and its connection hold a connector bound to the
    creating request's workspace, not the shared connector."""
    api = elsewhere

    _post_alices_property(api)

    for runtime in (
        api.connectors.properties[_key(api, "alice", PROPERTY)],
        api.connectors.connections[_key(api, "alice", CONNECTION)],
    ):
        assert runtime.kg_connector is not api.kg
        assert runtime.kg_connector.get_graph_uri() == api.workspaces["alice"]


def test_a_refresh_builds_its_own_connector_for_the_same_uri(elsewhere):
    """BE-12: Bob's refresh does not reuse Alice's disconnected connector
    registered under the same connection URI; it builds his own from his
    settings. His failed start marks only his connection; Alice's connector
    and her property are left alone."""
    api = elsewhere
    _post_alices_property(api)
    alice_runtime = api.connectors.connections[_key(api, "alice", CONNECTION)]
    _in_graph(api, "bob").save_node(
        Connection(uri=CONNECTION, type="mqtt", host="bob.invalid", port=1884)
    )
    FakeMQTTClient.unreachable = True

    response = api.client.post("/connections/refresh", headers=_auth(api, "bob"))
    assert response.status_code == 200, response.text
    api.pool.drain()

    bob_runtime = api.connectors.connections[_key(api, "bob", CONNECTION)]
    assert bob_runtime is not alice_runtime
    assert (bob_runtime.host, bob_runtime.port) == ("bob.invalid", 1884)
    assert api.connectors.connections[_key(api, "alice", CONNECTION)] is alice_runtime
    alice_property = api.connectors.properties[_key(api, "alice", PROPERTY)]
    assert alice_property.connector is alice_runtime
    assert _node(api, "alice", CONNECTION).isConnected is None
    bob_connection = _node(api, "bob", CONNECTION)
    assert str(bob_connection.host) == "bob.invalid"
    assert bob_connection.isConnected is False


def test_a_queued_retry_failing_after_a_switch_keeps_both_connections(
    elsewhere, bob_switches
):
    """Alice refreshes her own disconnected connection. Before the queued
    restart fails, Bob, who has a connection with the same URI and other
    settings, switches workspace. Only Alice's connection is marked as not
    connected; Bob's is unchanged."""
    api = elsewhere
    _post_alices_property(api)
    _in_graph(api, "bob").save_node(
        Connection(uri=CONNECTION, type="mqtt", host="bob.invalid", port=1884)
    )

    response = api.client.post("/connections/refresh", headers=_auth(api, "alice"))
    assert response.status_code == 200, response.text
    assert api.pool.queued  # the restart waits in the pool
    bob_switches()
    FakeMQTTClient.unreachable = True
    api.pool.drain()

    bob_connection = _node(api, "bob", CONNECTION)
    assert str(bob_connection.host) == "bob.invalid"
    assert int(bob_connection.port) == 1884
    assert bob_connection.isConnected is None
    alice_connection = _node(api, "alice", CONNECTION)
    assert str(alice_connection.host) == "broker.invalid"
    assert alice_connection.isConnected is False


def test_a_saved_connection_start_failing_after_a_switch(elsewhere, bob_switches):
    """A connection saved through ``POST /kg/connection`` keeps the graph it
    was saved in. Its queued start fails after Bob, who has a connection
    with the same URI and other settings, switched workspace: only Alice's
    status changes."""
    api = elsewhere
    _in_graph(api, "bob").save_node(
        Connection(uri=CONNECTION, type="mqtt", host="bob.invalid", port=1884)
    )
    response = api.client.post(
        "/kg/connection",
        params={"overwrite": "true"},  # stored by ``elsewhere``
        json={
            "uri": CONNECTION,
            "type": "mqtt",
            "host": "broker.invalid",
            "port": 1883,
        },
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200, response.text
    assert api.pool.queued  # the start waits in the pool
    bob_switches()
    FakeMQTTClient.unreachable = True
    api.pool.drain()

    bob_connection = _node(api, "bob", CONNECTION)
    assert str(bob_connection.host) == "bob.invalid"
    assert int(bob_connection.port) == 1884
    assert bob_connection.isConnected is None
    alice_connection = _node(api, "alice", CONNECTION)
    assert str(alice_connection.host) == "broker.invalid"
    assert alice_connection.isConnected is False


def test_a_refresh_keeps_the_callers_workspace_while_another_user_switches(
    elsewhere, bob_switches, monkeypatch
):
    """Alice's refresh reads her connection and builds its runtime through
    her request's workspace. Bob switching workspace while the secrets are
    resolved (between reading the node and building the runtime) changes
    nothing: the runtime and its failed start stay in Alice's workspace, and
    Bob's connection with the same URI is untouched."""
    api = elsewhere
    _in_graph(api, "bob").save_node(
        Connection(uri=CONNECTION, type="mqtt", host="bob.invalid", port=1884)
    )
    resolve = api.connectors.resolve_user_secret
    switched = []

    def resolve_while_bob_switches(username, path):
        if not switched:
            switched.append(True)
            bob_switches()
        return resolve(username, path)

    monkeypatch.setattr(
        api.connectors, "resolve_user_secret", resolve_while_bob_switches
    )
    FakeMQTTClient.unreachable = True

    response = api.client.post("/connections/refresh", headers=_auth(api, "alice"))
    assert response.status_code == 200, response.text
    api.pool.drain()

    runtime = api.connectors.connections[_key(api, "alice", CONNECTION)]
    assert runtime.kg_connector.get_graph_uri() == api.workspaces["alice"]
    bob_connection = _node(api, "bob", CONNECTION)
    assert str(bob_connection.host) == "bob.invalid"
    assert bob_connection.isConnected is None
    assert _node(api, "alice", CONNECTION).isConnected is False


def _statuses(api, user):
    graph = api.kg_service.dataset.graph(URIRef(api.workspaces[user]))
    predicate = Connection.mapping["isConnected"]
    return [o.toPython() for o in graph.objects(URIRef(CONNECTION), predicate)]


def test_a_failed_start_sets_the_status_in_one_update(fresh, monkeypatch):
    """The status is replaced by a single update that reads nothing first,
    so a status saved concurrently cannot be left next to it; nothing is
    written for a connection that is not stored in the graph."""
    api = fresh
    alice_kg = _in_graph(api, "alice")
    runtime = types.SimpleNamespace(
        uri=CONNECTION,
        kg_connector=alice_kg,
        is_connected=True,
        stop=lambda **kwargs: None,
    )
    key = _key(api, "alice", CONNECTION)
    api.connectors.connections[key] = runtime
    api.connectors._mark_start_failed(key, runtime)
    assert not _in_workspace(api, "alice", CONNECTION)

    alice_kg.save_node(
        Connection(
            uri=CONNECTION,
            type="mqtt",
            host="broker.invalid",
            port=1883,
            isConnected=True,
        )
    )
    reads, writes = [], []
    query, update = api.kg_service.graph_query, api.kg_service.graph_update
    monkeypatch.setattr(
        api.kg_service,
        "graph_query",
        lambda q, accept: reads.append(q) or query(q, accept),
    )
    monkeypatch.setattr(
        api.kg_service, "graph_update", lambda u: writes.append(u) or update(u)
    )

    api.connectors._mark_start_failed(key, runtime)

    assert reads == []
    assert len(writes) == 1
    assert _statuses(api, "alice") == [False]
    assert runtime.is_connected is False
    assert str(_node(api, "alice", CONNECTION).host) == "broker.invalid"


def test_a_connection_that_cannot_be_built_is_marked_in_its_own_workspace(
    fresh, monkeypatch
):
    """Building Alice's connector fails (not for a missing secret). Only the
    stored status of her connection changes, in one update through the
    connector she gave, that reads nothing first: the copy of the node the
    call was given is not written back, and Bob's connection with the same
    URI is untouched."""
    api = fresh
    for user in USERS:
        _in_graph(api, user).save_node(
            Connection(
                uri=CONNECTION,
                type="mqtt",
                host=f"{user}.invalid",
                port=1883,
                isConnected=True,
            )
        )
    stale = _node(api, "alice", CONNECTION)
    stale.host = "stale.invalid"

    def cannot_build(*args, **kwargs):
        raise RuntimeError("cannot build")

    monkeypatch.setattr(api.connectors, "create_connector", cannot_build)
    reads, writes = [], []
    query, update = api.kg_service.graph_query, api.kg_service.graph_update
    monkeypatch.setattr(
        api.kg_service,
        "graph_query",
        lambda q, accept: reads.append(q) or query(q, accept),
    )
    monkeypatch.setattr(
        api.kg_service, "graph_update", lambda u: writes.append(u) or update(u)
    )

    result = api.connectors.update_connection_node(
        stale, username="alice", kg_connector=_in_graph(api, "alice")
    )

    assert result is None
    assert reads == []
    assert len(writes) == 1
    monkeypatch.undo()
    assert _statuses(api, "alice") == [False]
    assert str(_node(api, "alice", CONNECTION).host) == "alice.invalid"
    assert _statuses(api, "bob") == [True]
    assert _key(api, "alice", CONNECTION) not in api.connectors.connections


def test_a_connection_whose_status_cannot_be_stored_either_is_an_error(
    fresh, monkeypatch
):
    """Building Alice's connector fails and so does storing its status: the
    request reports the error instead of a saved connection, as before."""
    api = fresh

    def fails(*args, **kwargs):
        raise RuntimeError("fails")

    monkeypatch.setattr(api.connectors, "create_connector", fails)
    monkeypatch.setattr(SINDITKGConnector, "set_connection_status", fails)

    response = api.client.post(
        "/kg/connection",
        json={"uri": CONNECTION, "type": "mqtt", "host": "x.invalid", "port": 1},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 500, response.text
    assert _key(api, "alice", CONNECTION) not in api.connectors.connections


CONNECTION_TYPES = ("mqtt", "influxdb", "postgresql", "s3")
S3_SECRET_PATH = "b31b/s3-secret"


def _credentials(kind, username="alice"):
    """The credentials a connection of ``kind`` needs to be built: an S3
    connection has no default access key or secret (BE-38)."""
    if kind != "s3":
        return {}
    vault = sys.modules["sindit.initialize_vault"].vault_service.get_vault(username)
    if vault.resolveSecret(S3_SECRET_PATH) is None:
        vault.storeSecret(S3_SECRET_PATH, secrets.token_hex(16))
    return {"username": "access-id", "passwordPath": S3_SECRET_PATH}


@pytest.mark.parametrize("kind", CONNECTION_TYPES)
def test_a_connection_writes_its_status_to_its_workspace_after_a_switch(
    elsewhere, bob_switches, kind
):
    """Alice saves a connection of each type; its runtime's status writes
    (made by its own thread when it connects or disconnects) land in her
    workspace after Bob, who has a connection with the same URI, switched
    workspace."""
    api = elsewhere
    _in_graph(api, "bob").save_node(
        Connection(uri=CONNECTION, type=kind, host="bob.invalid", port=1884)
    )
    response = api.client.post(
        "/kg/connection",
        params={"overwrite": "true"},  # stored by ``elsewhere``
        json={
            "uri": CONNECTION,
            "type": kind,
            "host": "alice.invalid",
            "port": 1,
            "configuration": {"dbname": "d"},  # needed by PostgreSQL
            **_credentials(kind),
        },
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200, response.text
    runtime = api.connectors.connections[_key(api, "alice", CONNECTION)]
    # Connects to nothing in this test.
    runtime.start = runtime.stop = lambda **kwargs: None
    api.pool.drain()

    bob_switches()
    runtime.update_connection_status(True)

    alice_connection = _node(api, "alice", CONNECTION)
    assert alice_connection.isConnected is True
    assert str(alice_connection.host) == "alice.invalid"
    bob_connection = _node(api, "bob", CONNECTION)
    assert bob_connection.isConnected is None
    assert str(bob_connection.host) == "bob.invalid"


# Property nodes of each connection type: (class, fields).
PROPERTY_TYPES = {
    "mqtt": (StreamingProperty, {"streamingTopic": TOPIC}),
    "influxdb": (
        TimeseriesProperty,
        {
            "timeseriesIdentifiers": {
                "measurement": "m",
                "field": "f",
                "org": "o",
                "bucket": "b",
            }
        },
    ),
    "postgresql": (
        DatabaseProperty,
        {"propertyIdentifiers": {"table": "t", "field": "f"}},
    ),
    "s3": (S3ObjectProperty, {"bucket": "b", "key": "k"}),
}


class RunningConnection:
    """Stands in for a running connector of the property's connection: it
    takes the property as an observer and does nothing else."""

    uri = CONNECTION

    def attach(self, prop):
        prop.connector = self

    def detach(self, prop):
        pass

    def stop(self, **kwargs):
        pass


@pytest.mark.parametrize("kind", PROPERTY_TYPES)
def test_a_property_writes_its_value_to_its_workspace_after_a_switch(
    fresh, bob_switches, kind
):
    """A property of each type, built for Alice's workspace, writes its value
    (an S3 property, its URL) there after Bob, who has a property with the
    same URI, switched workspace."""
    api = fresh
    cls, fields = PROPERTY_TYPES[kind]
    for user in USERS:
        kg = _in_graph(api, user)
        kg.save_node(Connection(uri=CONNECTION, type=kind, host="x.invalid", port=1))
        kg.save_node(
            cls(
                uri=PROPERTY,
                label=f"{user}'s",
                propertyConnection={"uri": CONNECTION},
                **fields,
            )
        )
    api.connectors.connections[_key(api, "alice", CONNECTION)] = RunningConnection()
    alice = _in_graph(api, "alice")
    prop = api.connectors.update_property_node(
        alice.load_node_by_uri(PROPERTY), username="alice", kg_connector=alice
    )
    assert prop is not None and prop.connector is not None
    bob_before = _triples(api, "bob", PROPERTY)

    bob_switches()
    if kind == "s3":
        prop._publish("alice's value", "download")
    else:
        prop.update_property_value_to_kg(
            PROPERTY, "alice's value", get_current_local_time()
        )

    assert str(_node(api, "alice", PROPERTY).propertyValue) == "alice's value"
    assert _triples(api, "bob", PROPERTY) == bob_before


# Every route (B2.1a): Alice's calls change only her workspace, where Bob has
# nodes with the same URIs.


@pytest.fixture
def seeded(fresh):
    """Both workspaces seeded (``_seed``)."""
    api = fresh
    _seed(api)
    return api


def _relationship(description):
    return {
        "uri": RELATIONSHIP,
        "relationshipType": "connectedTo",
        "relationshipDescription": description,
        "relationshipSource": {"uri": NODE},
        "relationshipTarget": {"uri": NODE},
    }


# Writes: (method, path, query parameters, JSON body, URI written).
WRITES = {
    "create asset": ("post", "/kg/asset", {}, {"uri": NEW, "label": "x"}, NEW),
    "create sindit_kg": ("post", "/kg/sindit_kg", {}, {"uri": NEW, "label": "x"}, NEW),
    "update node": (
        "post",
        "/kg/node",
        {},
        {"uri": NODE, "label": "alice's update"},
        NODE,
    ),
    "delete node": ("delete", "/kg/node", {"node_uri": NODE}, None, NODE),
    "create relationship": (
        "post",
        "/kg/relationship",
        {},
        _relationship("alice's update"),
        RELATIONSHIP,
    ),
    "delete relationship": (
        "delete",
        "/kg/relationship",
        {"relationship_uri": RELATIONSHIP},
        None,
        RELATIONSHIP,
    ),
    "create AI deployment": (
        "post",
        "/ai_deployment/deployment",
        {},
        {"uri": NEW, "deploymentDescription": "x"},
        NEW,
    ),
    "create AI inference property": (
        "post",
        "/ai_inference/property",
        {},
        {"uri": NEW, "label": "x"},
        NEW,
    ),
}


def _triples(api, user, uri):
    graph = api.kg_service.dataset.graph(URIRef(api.workspaces[user]))
    return set(graph.triples((URIRef(uri), None, None)))


@pytest.mark.parametrize("name", WRITES)
def test_a_write_changes_only_the_callers_workspace(seeded, name):
    api = seeded
    method, path, params, body, uri = WRITES[name]
    alice_before = _triples(api, "alice", uri)
    bob_before = _triples(api, "bob", uri)

    response = api.client.request(
        method, path, params=params, json=body, headers=_auth(api, "alice")
    )

    assert response.status_code == 200, response.text
    assert response.json().get("result") is not False, response.text
    assert _triples(api, "alice", uri) != alice_before
    assert _triples(api, "bob", uri) == bob_before


def _first_chunk(api, monkeypatch):
    """Stop the route's generator, which loops until the client leaves,
    after its first chunk; fail if none comes."""
    real = api.kg_endpoints.get_streaming_property

    async def first_chunk(**kwargs):
        chunks = real(**kwargs)
        try:
            yield await asyncio.wait_for(chunks.__anext__(), timeout=MEET_TIMEOUT)
        finally:
            await chunks.aclose()

    monkeypatch.setattr(api.kg_endpoints, "get_streaming_property", first_chunk)


def test_a_stream_reads_the_callers_workspace(seeded, monkeypatch):
    """``/kg/stream`` checks the node and hands its generator the caller's
    workspace, which it keeps reading whatever later requests do. Bob has no
    property at that URI, so a check in his graph fails."""
    api = seeded
    _in_graph(api, "alice").save_node(
        StreamingProperty(
            **_streaming_property("alice's"),
            propertyValue="21.5",
            propertyValueTimestamp="2026-12-07T10:00:00",
        )
    )
    _first_chunk(api, monkeypatch)

    response = api.client.get(
        "/kg/stream", params={"node_uri": PROPERTY}, headers=_auth(api, "alice")
    )

    assert response.status_code == 200, response.text
    assert json.loads(response.text)["propertyDescription"] == "alice's"


def test_the_stream_generator_keeps_its_workspace(seeded):
    api = seeded
    alice = _in_graph(api, "alice")
    alice.save_node(
        StreamingProperty(
            **_streaming_property("alice's"),
            propertyValue="21.5",
            propertyValueTimestamp="2026-12-07T10:00:00",
        )
    )

    async def first():
        chunks = api.kg_endpoints.get_streaming_property(
            kg=alice, node_uri=PROPERTY, refresh_rate=1
        )
        try:
            return await chunks.__anext__()
        finally:
            await chunks.aclose()

    assert json.loads(asyncio.run(first()))["propertyDescription"] == "alice's"


def test_the_stream_generator_ends_when_the_server_shuts_down(seeded):
    """uvicorn waits for every response to end before the app's shutdown
    handlers run: once the shutdown has begun, the stream ends, also while it
    waits for its next read (B11.2; test_shutdown.py stops a server)."""
    api = seeded
    alice = _in_graph(api, "alice")
    alice.save_node(
        StreamingProperty(
            **_streaming_property("alice's"),
            propertyValue="21.5",
            propertyValueTimestamp="2026-12-07T10:00:00",
        )
    )
    shutdown = api.kg_endpoints.shutdown

    async def read_all():
        chunks = api.kg_endpoints.get_streaming_property(
            kg=alice, node_uri=PROPERTY, refresh_rate=600
        )
        first = await chunks.__anext__()
        shutdown.begin()
        return first, [chunk async for chunk in chunks]

    try:
        first, rest = asyncio.run(asyncio.wait_for(read_all(), MEET_TIMEOUT))
    finally:
        shutdown.reset()

    assert json.loads(first)["propertyDescription"] == "alice's"
    assert rest == []


def test_the_stream_generator_ends_at_shutdown_during_a_read(seeded):
    """A read GraphDB does not answer (up to GRAPHDB_TIMEOUT) does not hold the
    stream once the shutdown has begun (B11.2)."""
    api = seeded
    alice = _in_graph(api, "alice")
    alice.save_node(
        StreamingProperty(
            **_streaming_property("alice's"),
            propertyValue="21.5",
            propertyValueTimestamp="2026-12-07T10:00:00",
        )
    )
    shutdown = api.kg_endpoints.shutdown
    reading = threading.Event()
    answer = threading.Event()

    class HeldAfterFirst:
        """``alice``, whose reads after the first wait for ``answer``."""

        reads = 0

        def load_node_by_uri(self, node_uri):
            self.reads += 1
            if self.reads > 1:
                reading.set()
                answer.wait(30)
            return alice.load_node_by_uri(node_uri)

    async def read_all():
        chunks = api.kg_endpoints.get_streaming_property(
            kg=HeldAfterFirst(), node_uri=PROPERTY, refresh_rate=1
        )
        first = await chunks.__anext__()
        rest = asyncio.ensure_future(_drain(chunks))
        while not reading.is_set():
            await asyncio.sleep(0.05)
        shutdown.begin()
        return first, await rest

    try:
        first, rest = asyncio.run(asyncio.wait_for(read_all(), MEET_TIMEOUT))
    finally:
        shutdown.reset()
        answer.set()

    assert json.loads(first)["propertyDescription"] == "alice's"
    assert rest == []


async def _drain(chunks):
    return [chunk async for chunk in chunks]


# AI nodes in search and stream (BE-22, BE-61)

NODE_ROUTES = ("/kg/node", "/kg/nodes", "/kg/nodes_by_type", "/kg/advanced_search_node")


def _model_classes(annotation):
    """The classes named in a response model (``List[Union[...]]``)."""
    args = typing.get_args(annotation)
    if not args:
        return {annotation}
    return set().union(*(_model_classes(arg) for arg in args))


@pytest.mark.parametrize("path", NODE_ROUTES)
def test_every_node_class_can_be_returned_by_the_node_routes(api, path):
    """A route that loads nodes of any class lists every class the loader
    can build (``NodeURIClassMapping``), else FastAPI rejects its answer."""
    (route,) = [
        r
        for r in api.app.routes
        if getattr(r, "path", None) == path and "GET" in r.methods
    ]

    missing = set(NodeURIClassMapping.values()) - _model_classes(route.response_model)

    assert not missing, sorted(c.__name__ for c in missing)


def _prediction(**values):
    return AIInferenceProperty(
        uri=PREDICTION,
        label="alice's prediction",
        responseField="predictions.0",
        **values,
    )


@pytest.mark.parametrize(
    "attribute, value, field",
    [
        ("deploymentDescription", "alice's deployment", "deploymentDescription"),
        ("responseField", "predictions.0", "responseField"),
    ],
)
def test_an_advanced_search_returns_matching_ai_nodes(seeded, attribute, value, field):
    api = seeded
    _in_graph(api, "alice").save_node(_prediction())

    response = api.client.get(
        "/kg/advanced_search_node",
        params={"attribute": attribute, "attribute_value": value, "operator": "eq"},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 200, response.text
    (node,) = response.json()
    assert node[field] == value


def test_a_stream_accepts_an_inference_property(seeded, monkeypatch):
    api = seeded
    _in_graph(api, "alice").save_node(
        _prediction(propertyValue="0.93", propertyValueTimestamp="2026-12-07T10:00:00")
    )
    _first_chunk(api, monkeypatch)

    response = api.client.get(
        "/kg/stream", params={"node_uri": PREDICTION}, headers=_auth(api, "alice")
    )

    assert response.status_code == 200, response.text
    node = json.loads(response.text)
    assert (node["propertyValue"], node["responseField"]) == ("0.93", "predictions.0")


def test_a_stream_still_refuses_a_node_that_is_no_streamed_property(
    seeded, monkeypatch
):
    api = seeded
    _first_chunk(api, monkeypatch)

    response = api.client.get(
        "/kg/stream", params={"node_uri": DEPLOYMENT}, headers=_auth(api, "alice")
    )

    assert response.status_code >= 400
    assert "is not a streaming, timeseries or AI inference property" in (
        response.json()["detail"]
    )


def test_invoke_passes_the_callers_workspace(seeded, monkeypatch):
    """``POST /ai_inference/invoke`` hands what it calls the caller's
    workspace."""
    api = seeded
    given = []

    def record(*args, kg_connector=None, **kwargs):
        given.append(kg_connector)
        return {}

    monkeypatch.setattr(api.ai_endpoints, "invoke_and_update", record)

    response = api.client.post(
        "/ai_inference/invoke",
        params={"property_uri": PREDICTION},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 200, response.text
    assert len(given) == 1
    assert given[0] is not api.kg
    assert given[0].get_graph_uri() == api.workspaces["alice"]


def _deployment(user, endpoint):
    return AIModelDeployment(
        uri=DEPLOYMENT,
        deploymentDescription=f"{user}'s deployment",
        endpointUrl=endpoint,
    )


@pytest.fixture
def ai(seeded, monkeypatch):
    """Both workspaces have a deployment with an endpoint at the same URI;
    invokers do not poll, and every model call is recorded (none is
    answered)."""
    api = seeded
    api.setup_ai = sys.modules["sindit.ai_inference.setup_ai_inference"]
    monkeypatch.setattr(api.setup_ai.AIModelInvoker, "_poll_loop", lambda self: None)
    api.model_calls = []

    def invoke(invoker, input_data):
        api.model_calls.append(invoker.uri)
        raise RuntimeError("no model in this test")

    monkeypatch.setattr(api.setup_ai.AIModelInvoker, "invoke", invoke)
    for user in USERS:
        _in_graph(api, user).save_node(
            _deployment(user, f"http://{user}-model.invalid/predict")
        )
    yield api
    for invoker in api.setup_ai.ai_model_invokers.values():
        invoker.stop(no_update_connection_status=True)
    api.setup_ai.ai_model_invokers.clear()
    api.setup_ai.ai_inference_properties.clear()
    api.setup_ai._orphaned_properties.clear()


def _post_prediction(api, user):
    return api.client.post(
        "/ai_inference/property",
        json={
            "uri": PREDICTION,
            "label": f"{user}'s prediction",
            "inferenceDeployment": {"uri": DEPLOYMENT},
        },
        headers=_auth(api, user),
    )


def test_an_ai_invoker_reads_and_writes_the_callers_workspace(ai, bob_switches):
    """Alice's inference property uses her deployment; the invokers built for
    it are bound to her workspace, and the deployment's status lands there.
    After Bob switches workspace, a prediction and a status change still
    land in Alice's workspace."""
    api = ai
    bob_before = {uri: _triples(api, "bob", uri) for uri in (DEPLOYMENT, PREDICTION)}

    response = _post_prediction(api, "alice")

    assert response.status_code == 200, response.text
    deployment_invoker = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
    property_invoker = api.setup_ai.ai_inference_properties[
        _key(api, "alice", PREDICTION)
    ]
    for runtime in (deployment_invoker, property_invoker):
        assert runtime.kg_connector.get_graph_uri() == api.workspaces["alice"]
    assert _node(api, "alice", DEPLOYMENT).isActive is True

    bob_switches()
    property_invoker.update_property_value_to_kg(
        PREDICTION, "alice's result", get_current_local_time()
    )
    deployment_invoker.update_connection_status(False)

    assert str(_node(api, "alice", PREDICTION).propertyValue) == "alice's result"
    assert _node(api, "alice", DEPLOYMENT).isActive is False
    assert {uri: _triples(api, "bob", uri) for uri in bob_before} == bob_before


def test_each_workspace_gets_its_own_ai_invokers(ai):
    """BE-12: Alice's invokers run; Bob saves and invokes nodes with the same
    URIs. He gets his own invokers, bound to his workspace, and his
    invocation uses them; Alice's are not used, replaced or stopped."""
    api = ai
    assert _post_prediction(api, "alice").status_code == 200
    deployment_invoker = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
    property_invoker = api.setup_ai.ai_inference_properties[
        _key(api, "alice", PREDICTION)
    ]
    response = api.client.post(
        "/ai_deployment/deployment",
        json=_deployment("bob", "http://bob-model.invalid/predict").model_dump(
            mode="json", exclude_none=True
        ),
        headers=_auth(api, "bob"),
    )
    assert response.status_code == 200, response.text
    assert _post_prediction(api, "bob").status_code == 200
    used = []
    bob_property = api.setup_ai.ai_inference_properties[_key(api, "bob", PREDICTION)]
    bob_property.update_value = lambda invoker, **kw: used.append(invoker) or {
        "value": None,
        "timestamp": None,
    }

    response = api.client.post(
        "/ai_inference/invoke",
        params={"property_uri": PREDICTION},
        headers=_auth(api, "bob"),
    )

    assert response.status_code == 200, response.text
    bob_deployment = api.setup_ai.ai_model_invokers[_key(api, "bob", DEPLOYMENT)]
    assert used == [bob_deployment]
    assert bob_deployment is not deployment_invoker
    assert bob_deployment.kg_connector.get_graph_uri() == api.workspaces["bob"]
    assert bob_property.connector is bob_deployment
    assert (
        api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
        is deployment_invoker
    )
    assert (
        api.setup_ai.ai_inference_properties[_key(api, "alice", PREDICTION)]
        is property_invoker
    )
    assert property_invoker.connector is deployment_invoker
    assert deployment_invoker.thread is not None  # not stopped


@pytest.mark.parametrize(
    "error, status",
    [
        (RuntimeError("no model in this test"), 502),
        (requests.exceptions.ConnectionError("refused"), 503),
    ],
)
def test_a_failed_invocation_answers_an_error_not_the_old_value(
    ai, monkeypatch, error, status
):
    """BE-40: the model call fails; ``POST /ai_inference/invoke`` answers
    with an error status and a generic message, not 200 with the stored
    value as a fresh result, and the stored value stays."""
    api = ai
    assert _post_prediction(api, "alice").status_code == 200
    _in_graph(api, "alice").update_node(
        {"uri": PREDICTION, "propertyValue": "yesterday's value"}
    )

    def invoke(invoker, input_data):
        api.model_calls.append(invoker.uri)
        raise error

    monkeypatch.setattr(api.setup_ai.AIModelInvoker, "invoke", invoke)

    response = api.client.post(
        "/ai_inference/invoke",
        params={"property_uri": PREDICTION},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == status, response.text
    assert "yesterday" not in response.text
    assert str(error) not in response.text
    assert api.model_calls == [DEPLOYMENT]
    assert str(_node(api, "alice", PREDICTION).propertyValue) == "yesterday's value"


def test_an_invocation_with_the_graph_down_answers_503(ai, monkeypatch):
    """GraphDB fails while the property is read: 503 and a generic message,
    not 400 with the database's error text."""
    api = ai
    assert _post_prediction(api, "alice").status_code == 200

    def down(*args, **kwargs):
        raise GraphDBQueryError("GraphDB said something internal")

    monkeypatch.setattr(api.kg_service, "graph_query", down)

    response = api.client.post(
        "/ai_inference/invoke",
        params={"property_uri": PREDICTION},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 503, response.text
    assert "internal" not in response.text


def test_a_successful_invocation_answers_the_new_value(ai, monkeypatch):
    api = ai
    assert _post_prediction(api, "alice").status_code == 200
    monkeypatch.setattr(
        api.setup_ai.AIModelInvoker, "invoke", lambda invoker, data: "fresh"
    )

    response = api.client.post(
        "/ai_inference/invoke",
        params={"property_uri": PREDICTION},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 200, response.text
    assert str(response.json()["value"]) == "fresh"
    assert response.json()["timestamp"]


def test_a_saved_property_gets_its_own_interval(ai):
    """BE-41: the property invoker built on save polls at the property's
    ``updateInterval``; the deployment node has none to read."""
    api = ai
    response = api.client.post(
        "/ai_inference/property",
        json={
            "uri": PREDICTION,
            "label": "alice's prediction",
            "inferenceDeployment": {"uri": DEPLOYMENT},
            "updateInterval": 5,
        },
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 200, response.text
    prop = api.setup_ai.ai_inference_properties[_key(api, "alice", PREDICTION)]
    assert prop.update_interval == 5


def test_a_queued_ai_refresh_starts_in_the_callers_workspace(ai, monkeypatch):
    """``POST /ai_inference/refresh`` queues the deployment's start; when the
    pool runs it later, the invoker is built from and writes its status to
    the caller's workspace."""
    api = ai
    pool = QueuedPool()
    monkeypatch.setattr(api.setup_ai, "_pool", pool)
    bob_before = _triples(api, "bob", DEPLOYMENT)

    response = api.client.post("/ai_inference/refresh", headers=_auth(api, "alice"))
    assert response.status_code == 200, response.text
    assert _key(api, "alice", DEPLOYMENT) not in api.setup_ai.ai_model_invokers
    assert len(pool.queued) == 1
    pool.drain()

    invoker = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
    assert invoker.kg_connector.get_graph_uri() == api.workspaces["alice"]
    assert _node(api, "alice", DEPLOYMENT).isActive is True
    assert _triples(api, "bob", DEPLOYMENT) == bob_before


def test_a_failed_ai_refresh_is_logged_without_its_text(ai, monkeypatch, caplog):
    """B4.2 (BE-31): the error of a background AI refresh is logged by its
    type; its text, which can quote a parsed graph with a keyed endpoint, is
    not."""
    api = ai

    def fail(**kwargs):
        raise ValueError("http://model.invalid/predict?code=" + "endpoint-key")

    monkeypatch.setattr(api.ai_endpoints, "initialize_ai_inference", fail)
    with caplog.at_level(logging.ERROR, logger="sindit"):
        response = api.client.post("/ai_inference/refresh", headers=_auth(api, "alice"))

    assert response.status_code == 200, response.text
    assert "AI inference refresh failed: ValueError" in caplog.text
    assert "endpoint-key" not in caplog.text


def test_overlapping_ai_starts_of_the_same_uri_each_get_their_own(ai, monkeypatch):
    """Alice and Bob start a deployment with the same URI at the same time:
    Bob's start begins while Alice's is between finding the slot empty and
    registering her invoker (her key lookup waits for his start, or for a
    moment if his start cannot get that far). Each gets an invoker of their
    own workspace, and both keep running."""
    api = ai
    alice_inside = threading.Event()
    bob_started, bob_inside = threading.Event(), threading.Event()

    def resolve(username, path):
        if username == "alice":
            alice_inside.set()
            assert bob_started.wait(MEET_TIMEOUT)
            bob_inside.wait(0.5)  # not reached when the starts are serialised
        else:
            bob_inside.set()
        return None

    monkeypatch.setattr(api.setup_ai, "resolve_user_secret", resolve)
    results, errors = {}, []

    def start(user):
        try:
            if user == "bob":
                bob_started.set()
            results[user] = api.setup_ai.update_deployment_invoker(
                _deployment(user, f"http://{user}-model.invalid/predict"),
                replace=True,
                username=user,
                kg_connector=_in_graph(api, user),
            )
        except Exception as e:  # reported below, with the user
            errors.append((user, e))

    alice = threading.Thread(target=start, args=("alice",))
    alice.start()
    assert alice_inside.wait(MEET_TIMEOUT)  # Alice's start is under way first
    bob = threading.Thread(target=start, args=("bob",))
    bob.start()
    for thread in (alice, bob):
        thread.join(timeout=4 * MEET_TIMEOUT)

    assert not errors, errors
    for user in USERS:
        running = api.setup_ai.ai_model_invokers[_key(api, user, DEPLOYMENT)]
        assert running is results[user]
        assert running.kg_connector.get_graph_uri() == api.workspaces[user]
        assert running.thread is not None  # not stopped


# Runtime registries keyed by workspace and URI (B2.2): BE-12, BE-39, BE-42,
# and the teardown and recovery of a failed replacement (decision 21).


def _post(api, user, path, body, overwrite=False):
    """POST ``body``; ``overwrite``: replace a node stored under its URI
    (a create without it answers 409, X-01)."""
    params = {"overwrite": "true"} if overwrite else {}
    response = api.client.post(path, json=body, params=params, headers=_auth(api, user))
    assert response.status_code == 200, response.text
    return response.json()


def _delete(api, user, uri):
    response = api.client.delete(
        "/kg/node", params={"node_uri": uri}, headers=_auth(api, user)
    )
    assert response.status_code == 200, response.text


def _mqtt_connection(host, **fields):
    return {"uri": CONNECTION, "type": "mqtt", "host": host, "port": 1883, **fields}


def test_the_same_connection_uri_in_two_workspaces_gets_two_connectors(fresh):
    """BE-12: Bob's MQTT connection runs with his property. Alice saves a
    connection with the same URI pointing at her broker, then deletes it.
    Bob's property stays on his connector, which keeps running."""
    api = fresh
    _post(api, "bob", "/kg/connection", _mqtt_connection("bob.invalid"))
    _post(api, "bob", "/kg/streaming_property", _streaming_property("bob's"))
    bob_connector = api.connectors.connections[_key(api, "bob", CONNECTION)]
    bob_property = api.connectors.properties[_key(api, "bob", PROPERTY)]
    assert bob_property.connector is bob_connector

    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))

    alice_connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    assert alice_connector is not bob_connector
    assert alice_connector.host == "alice.invalid"
    assert alice_connector._observers == {}
    assert api.connectors.connections[_key(api, "bob", CONNECTION)] is bob_connector
    assert bob_connector._observers == {PROPERTY: bob_property}

    _delete(api, "alice", CONNECTION)

    assert _key(api, "alice", CONNECTION) not in api.connectors.connections
    assert alice_connector.retired
    assert api.connectors.connections[_key(api, "bob", CONNECTION)] is bob_connector
    assert bob_property.connector is bob_connector
    assert not bob_connector.retired


def test_a_second_connection_save_wins(fresh, monkeypatch):
    """BE-42: Alice saves her connection twice quickly, while the first
    start still waits in the pool. The second configuration is the one that
    starts; the first connector never does."""
    api = fresh
    pool = QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)
    started = []
    monkeypatch.setattr(
        connector_mqtt.MQTTConnector, "start", lambda self, **kw: started.append(self)
    )
    _post(api, "alice", "/kg/connection", _mqtt_connection("first.invalid"))
    first = api.connectors.connections[_key(api, "alice", CONNECTION)]
    _post(
        api,
        "alice",
        "/kg/connection",
        _mqtt_connection("second.invalid"),
        overwrite=True,
    )
    second = api.connectors.connections[_key(api, "alice", CONNECTION)]

    pool.drain()

    assert second is not first and second.host == "second.invalid"
    assert started == [second]
    assert first.retired


def test_a_second_property_save_wins(fresh, monkeypatch):
    """BE-42: Alice saves her streaming property twice quickly, with another
    topic the second time, while the first update still waits in the pool.
    The property built is the second one."""
    api = fresh
    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
    pool = QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)
    _post(api, "alice", "/kg/streaming_property", _streaming_property("first"))
    second = {**_streaming_property("second"), "streamingTopic": "factory/other"}
    _post(api, "alice", "/kg/streaming_property", second, overwrite=True)

    pool.drain()

    prop = api.connectors.properties[_key(api, "alice", PROPERTY)]
    assert prop.topic == "factory/other"
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    assert connector._observers == {PROPERTY: prop}


def test_a_connection_whose_secret_is_gone_stops_and_recovers(fresh):
    """Decision 21, moved to B2.2: Alice's connection runs with a secret from
    her vault. Once the secret is gone, saving the connection stops her
    connector and marks it as not connected; her property waits. Bob's
    connection with the same URI keeps running. When the secret is back,
    saving the connection starts it again with her property attached."""
    api = fresh
    vault = sys.modules["sindit.initialize_vault"].vault_service.get_vault("alice")
    path = "b22/connection-password"
    vault.storeSecret(path, secrets.token_hex(16))
    alice_body = _mqtt_connection("alice.invalid", username="sensor", passwordPath=path)
    try:
        _post(api, "bob", "/kg/connection", _mqtt_connection("bob.invalid"))
        _post(api, "bob", "/kg/streaming_property", _streaming_property("bob's"))
        _post(api, "alice", "/kg/connection", alice_body)
        _post(api, "alice", "/kg/streaming_property", _streaming_property("alice's"))
        old = api.connectors.connections[_key(api, "alice", CONNECTION)]
        old_property = api.connectors.properties[_key(api, "alice", PROPERTY)]
        bob_connector = api.connectors.connections[_key(api, "bob", CONNECTION)]
        bob_property = api.connectors.properties[_key(api, "bob", PROPERTY)]
        vault.deleteSecret(path)

        assert "status" not in _post(
            api, "alice", "/kg/connection", alice_body, overwrite=True
        )

        assert _key(api, "alice", CONNECTION) not in api.connectors.connections
        assert old.retired and old._observers == {}
        assert _key(api, "alice", PROPERTY) not in api.connectors.properties
        assert old_property.connector is None
        assert _node(api, "alice", CONNECTION).isConnected is False
        assert api.connectors.connections[_key(api, "bob", CONNECTION)] is bob_connector
        assert bob_property.connector is bob_connector
        assert not bob_connector.retired

        vault.storeSecret(path, secrets.token_hex(16))
        _post(api, "alice", "/kg/connection", alice_body, overwrite=True)

        new = api.connectors.connections[_key(api, "alice", CONNECTION)]
        new_property = api.connectors.properties[_key(api, "alice", PROPERTY)]
        assert new is not old and new_property is not old_property
        assert new._observers == {PROPERTY: new_property}
        assert new_property.connector is new
        assert TOPIC in new.client.subscribed
    finally:
        if vault.resolveSecret(path) is not None:
            vault.deleteSecret(path)


def _post_deployment(api, user, endpoint):
    """Save ``user``'s deployment; without ``endpoint`` it has none."""
    body = _deployment(user, endpoint or "http://unused.invalid").model_dump(
        mode="json", exclude_none=True
    )
    if endpoint is None:
        del body["endpointUrl"]
    return _post(api, user, "/ai_deployment/deployment", body)


def test_deleting_an_ai_property_stops_its_invoker(ai):
    """BE-39: Alice deletes her inference property; its invoker is detached
    from her deployment's, so it is no longer run. Bob's property with the
    same URI keeps its invoker."""
    api = ai
    for user in USERS:
        assert _post_prediction(api, user).status_code == 200
    deployment = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
    prop = api.setup_ai.ai_inference_properties[_key(api, "alice", PREDICTION)]
    bob_prop = api.setup_ai.ai_inference_properties[_key(api, "bob", PREDICTION)]

    _delete(api, "alice", PREDICTION)

    assert _key(api, "alice", PREDICTION) not in api.setup_ai.ai_inference_properties
    assert deployment._observers == {} and prop.connector is None
    assert api.setup_ai.ai_inference_properties[_key(api, "bob", PREDICTION)] is (
        bob_prop
    )
    assert bob_prop.connector is not None


def test_deleting_a_deployment_stops_its_invoker(ai):
    """BE-39: Alice deletes her deployment; its invoker stops and its
    property invokers go. Bob's deployment with the same URI keeps running."""
    api = ai
    for user in USERS:
        assert _post_prediction(api, user).status_code == 200
    deployment = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
    bob_deployment = api.setup_ai.ai_model_invokers[_key(api, "bob", DEPLOYMENT)]

    _delete(api, "alice", DEPLOYMENT)

    assert _key(api, "alice", DEPLOYMENT) not in api.setup_ai.ai_model_invokers
    assert deployment.thread is None  # stopped
    assert _key(api, "alice", PREDICTION) not in api.setup_ai.ai_inference_properties
    assert api.setup_ai.ai_model_invokers[_key(api, "bob", DEPLOYMENT)] is (
        bob_deployment
    )
    assert bob_deployment.thread is not None


def test_clearing_the_endpoint_stops_the_invoker_until_it_is_set_again(ai):
    """BE-39 and the recovery of !10 findings 10 and 14: Alice clears her
    deployment's endpoint; its invoker stops and her property waits (an
    invocation finds no invoker). When she sets an endpoint again, the new
    invoker runs her property again, also on demand."""
    api = ai
    assert _post_prediction(api, "alice").status_code == 200
    old = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]

    _post_deployment(api, "alice", None)

    assert _key(api, "alice", DEPLOYMENT) not in api.setup_ai.ai_model_invokers
    assert old.thread is None  # stopped
    assert _key(api, "alice", PREDICTION) not in api.setup_ai.ai_inference_properties
    response = api.client.post(
        "/ai_inference/invoke",
        params={"property_uri": PREDICTION},
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 400, response.text

    _post_deployment(api, "alice", "http://alice-model.invalid/v2")

    new = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
    prop = api.setup_ai.ai_inference_properties[_key(api, "alice", PREDICTION)]
    assert new is not old and prop.connector is new
    used = []
    prop.update_value = lambda invoker, **kw: used.append(invoker) or {
        "value": None,
        "timestamp": None,
    }
    response = api.client.post(
        "/ai_inference/invoke",
        params={"property_uri": PREDICTION},
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200, response.text
    assert used == [new]


def test_a_second_ai_start_wins(ai, monkeypatch):
    """BE-42: two background starts of Alice's deployment, the second with
    another endpoint, while the first still waits in the pool: the invoker
    built is the second one."""
    api = ai
    pool = QueuedPool()
    monkeypatch.setattr(api.setup_ai, "_pool", pool)
    alice = _in_graph(api, "alice")
    for endpoint in ("http://first.invalid", "http://second.invalid"):
        api.setup_ai.update_deployment_invoker(
            _deployment("alice", endpoint),
            async_start=True,
            username="alice",
            kg_connector=alice,
        )

    pool.drain()

    invoker = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
    assert invoker.deployment_node.endpointUrl == "http://second.invalid"


def test_only_the_newest_request_is_current_and_finished_keys_are_forgotten():
    """BE-42 (and !10 finding 16): a request made later supersedes one still
    in progress, whatever order they finish in; a request that only makes
    sure a runtime exists waits for one in progress; nothing is kept for a
    key once its requests are done."""
    tickets = Tickets()
    first = tickets.take("key")
    second = tickets.take("key")
    other = tickets.take("other")

    assert not tickets.is_current("key", first)
    assert tickets.is_current("key", second)
    assert tickets.is_current("other", other)
    assert tickets.take("key", supersede=False) is None
    tickets.release("key", second)
    assert not tickets.is_current("key", first)  # still superseded
    tickets.release("key", first)
    tickets.release("other", other)

    assert tickets._keys == {}
    ensure = tickets.take("key", supersede=False)
    assert tickets.is_current("key", ensure)
    tickets.release("key", ensure)
    assert tickets._keys == {}


# Review round 1 of !22: requests ordered per key, recovery and status
# writes.


def test_a_queued_ai_start_does_nothing_after_a_delete_or_cleared_endpoint(ai):
    """Finding 1: a refresh queued Alice's deployment start; she then deletes
    the deployment (or clears its endpoint). Running the queued start
    afterwards starts nothing."""
    api = ai
    for change in ("delete", "clear"):
        pool = QueuedPool()
        api.setup_ai._pool, saved = pool, api.setup_ai._pool
        try:
            _in_graph(api, "alice").save_node(
                _deployment("alice", "http://alice-model.invalid/predict")
            )
            response = api.client.post(
                "/ai_inference/refresh", headers=_auth(api, "alice")
            )
            assert response.status_code == 200, response.text
            assert pool.queued
            if change == "delete":
                _delete(api, "alice", DEPLOYMENT)
            else:
                _post_deployment(api, "alice", None)

            pool.drain()
        finally:
            api.setup_ai._pool = saved

        assert _key(api, "alice", DEPLOYMENT) not in api.setup_ai.ai_model_invokers


def test_a_queued_property_update_does_nothing_after_a_delete(fresh, monkeypatch):
    """Finding 2: Alice's property update waits in the pool when she deletes
    the property: no observer is attached afterwards."""
    api = fresh
    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
    pool = QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)
    _post(api, "alice", "/kg/streaming_property", _streaming_property("alice's"))
    _delete(api, "alice", PROPERTY)

    pool.drain()

    assert _key(api, "alice", PROPERTY) not in api.connectors.properties
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    assert connector._observers == {}


def test_saving_a_property_without_connection_detaches_it(fresh):
    """Finding 2: a property saved again without ``propertyConnection`` has
    no runtime any more."""
    api = fresh
    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
    _post(api, "alice", "/kg/streaming_property", _streaming_property("alice's"))
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    body = _streaming_property("alice's")
    del body["propertyConnection"]

    _post(api, "alice", "/kg/streaming_property", body, overwrite=True)

    assert _key(api, "alice", PROPERTY) not in api.connectors.properties
    assert connector._observers == {}


def test_a_slow_failing_refresh_leaves_a_newer_save_alone(fresh, monkeypatch):
    """Finding 3: Alice's refresh reads her connection and waits in the vault
    lookup; meanwhile she saves the connection with new settings, which
    starts. The refresh then fails (its secret is gone): it neither stops
    the newer connector nor marks the connection as not connected."""
    api = fresh
    path = "b22/slow-refresh"
    _post(api, "alice", "/kg/connection", _mqtt_connection("old.invalid"))
    _in_graph(api, "alice").save_node(
        Connection(
            uri=CONNECTION,
            type="mqtt",
            host="old.invalid",
            port=1883,
            username="sensor",
            passwordPath=path,
        )
    )
    resolve = api.connectors.resolve_user_secret
    saved = []

    def resolve_while_alice_saves(username, secret_path):
        if secret_path == path and not saved:
            saved.append(True)
            _post(
                api,
                "alice",
                "/kg/connection",
                _mqtt_connection("new.invalid"),
                overwrite=True,
            )
            _in_graph(api, "alice").set_connection_status(CONNECTION, True)
        return resolve(username, secret_path)

    monkeypatch.setattr(
        api.connectors, "resolve_user_secret", resolve_while_alice_saves
    )

    api.connectors.refresh_connection(
        CONNECTION, username="alice", kg_connector=_in_graph(api, "alice")
    )

    assert saved
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    assert connector.host == "new.invalid" and not connector.retired
    assert _node(api, "alice", CONNECTION).isConnected is True


def test_a_property_attached_while_its_connection_is_replaced(
    fresh, monkeypatch, unordered_writes
):
    """Finding 4: Alice's connection is replaced while her property is being
    attached to it. The property ends attached to, and registered with, the
    connection that is registered."""
    api = fresh
    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
    old = api.connectors.connections[_key(api, "alice", CONNECTION)]
    attach = type(old).attach
    replaced = []

    def attach_while_replaced(self, prop):
        if self is old and not replaced:
            replaced.append(True)
            _post(
                api,
                "alice",
                "/kg/connection",
                _mqtt_connection("other.invalid"),
                overwrite=True,
            )
        attach(self, prop)

    monkeypatch.setattr(type(old), "attach", attach_while_replaced)

    _post(api, "alice", "/kg/streaming_property", _streaming_property("alice's"))

    assert replaced
    new = api.connectors.connections[_key(api, "alice", CONNECTION)]
    prop = api.connectors.properties[_key(api, "alice", PROPERTY)]
    assert new is not old and prop.connector is new
    assert new._observers == {PROPERTY: prop} and old._observers == {}


def test_replacing_a_connection_by_another_type_stops_the_old_one(fresh, monkeypatch):
    """Finding 5: Alice's MQTT connection with a property is saved again as
    an S3 connection. The MQTT connector stops, the S3 one is registered
    and started; the MQTT property does not fit and waits."""
    api = fresh
    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
    _post(api, "alice", "/kg/streaming_property", _streaming_property("alice's"))
    old = api.connectors.connections[_key(api, "alice", CONNECTION)]
    started = []
    s3 = sys.modules["sindit.connectors.connector_s3"].S3Connector
    monkeypatch.setattr(s3, "start", lambda self, **kw: started.append(self))
    stopped = []
    monkeypatch.setattr(
        type(old), "stop", lambda self, **kw: stopped.append(self), raising=True
    )

    s3_body = {**_mqtt_connection("s3.invalid"), "type": "s3", **_credentials("s3")}
    _post(api, "alice", "/kg/connection", s3_body, overwrite=True)

    new = api.connectors.connections[_key(api, "alice", CONNECTION)]
    assert isinstance(new, s3) and started == [new]
    assert old.retired and old in stopped
    assert old._observers == {}
    assert _key(api, "alice", PROPERTY) not in api.connectors.properties

    # Round 2, finding 5: back to MQTT, the property waiting runs again.
    _post(
        api,
        "alice",
        "/kg/connection",
        _mqtt_connection("alice.invalid"),
        overwrite=True,
    )
    mqtt = api.connectors.connections[_key(api, "alice", CONNECTION)]
    prop = api.connectors.properties[_key(api, "alice", PROPERTY)]
    assert prop.connector is mqtt and new.retired


def test_a_replaced_connector_writes_no_status(fresh):
    """Finding 6: a status change reported by a replaced connector (its
    broker callback) is not stored over its successor's."""
    api = fresh
    _post(api, "alice", "/kg/connection", _mqtt_connection("old.invalid"))
    old = api.connectors.connections[_key(api, "alice", CONNECTION)]
    _post(
        api, "alice", "/kg/connection", _mqtt_connection("new.invalid"), overwrite=True
    )
    _in_graph(api, "alice").set_connection_status(CONNECTION, False)

    old._on_connect(old.client, None, None, 0)

    assert _node(api, "alice", CONNECTION).isConnected is False
    assert str(_node(api, "alice", CONNECTION).host) == "new.invalid"


def test_a_cleared_endpoint_marks_the_deployment_inactive(ai):
    """Finding 7: Alice's active deployment is saved without an endpoint:
    its invoker stops and the stored ``isActive`` becomes false; nothing
    else of the node is written back."""
    api = ai
    _post_deployment(api, "alice", "http://alice-model.invalid/predict")
    assert _node(api, "alice", DEPLOYMENT).isActive is True

    _post_deployment(api, "alice", None)

    assert _node(api, "alice", DEPLOYMENT).isActive is False


def test_invoke_uses_the_deployment_the_property_names_now(ai, monkeypatch):
    """Finding 8: Alice's property moves to another deployment in the
    knowledge graph; an invocation calls the new deployment's invoker, not
    the one the property was attached to."""
    api = ai
    other = EX + "other-deployment"
    assert _post_prediction(api, "alice").status_code == 200
    _post(
        api,
        "alice",
        "/ai_deployment/deployment",
        {"uri": other, "endpointUrl": "http://other.invalid/predict"},
    )
    _in_graph(api, "alice").save_node(
        AIInferenceProperty(
            uri=PREDICTION,
            label="alice's prediction",
            inferenceDeployment={"uri": other},
        )
    )
    used = []
    monkeypatch.setattr(
        api.setup_ai.AIInferencePropertyInvoker,
        "update_value",
        lambda self, invoker, **kw: used.append(invoker)
        or {"value": None, "timestamp": None},
    )

    response = api.client.post(
        "/ai_inference/invoke",
        params={"property_uri": PREDICTION},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 200, response.text
    assert used == [api.setup_ai.ai_model_invokers[_key(api, "alice", other)]]


def test_a_refresh_does_not_cancel_a_pending_save(fresh, monkeypatch):
    """Finding 9: with an update of Alice's property waiting in the pool, she
    saves it with a new topic, then asks for a refresh without replace. The
    saved topic is the one that runs."""
    api = fresh
    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
    _post(api, "alice", "/kg/streaming_property", _streaming_property("alice's"))
    pool = QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)
    _post(
        api,
        "alice",
        "/kg/streaming_property",
        _streaming_property("alice's"),
        overwrite=True,
    )
    body = {**_streaming_property("alice's"), "streamingTopic": "factory/other"}
    _post(api, "alice", "/kg/streaming_property", body, overwrite=True)
    response = api.client.post(
        "/property/refresh",
        params={"property_uri": PROPERTY},
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200, response.text

    pool.drain()

    prop = api.connectors.properties[_key(api, "alice", PROPERTY)]
    assert prop.topic == "factory/other"


def test_a_cold_refresh_keeps_the_properties_of_a_connection_not_built(fresh):
    """Finding 10: nothing runs; a bulk refresh cannot build Alice's
    connection (its secret is missing). Once the secret is stored and the
    connection saved, it starts with her property."""
    api = fresh
    vault = sys.modules["sindit.initialize_vault"].vault_service.get_vault("alice")
    path = "b22/cold-refresh"
    body = _mqtt_connection("alice.invalid", username="sensor", passwordPath=path)
    # The bulk refresh finds properties through the SINDIT ontology (in
    # GraphDB it is preloaded).
    api.kg_service.dataset.parse(
        Path(__file__).parents[2] / "GraphDB" / "graph_model" / "SINDITKG.ttl",
        format="turtle",
    )
    alice = _in_graph(api, "alice")
    alice.save_node(Connection(**body))
    alice.save_node(StreamingProperty(**_streaming_property("alice's")))
    try:
        response = api.client.post(
            "/connections/refresh",
            params={"replace": "true"},
            headers=_auth(api, "alice"),
        )
        assert response.status_code == 200, response.text
        assert _key(api, "alice", PROPERTY) not in api.connectors.properties

        vault.storeSecret(path, secrets.token_hex(16))
        _post(api, "alice", "/kg/connection", body, overwrite=True)

        connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
        prop = api.connectors.properties[_key(api, "alice", PROPERTY)]
        assert prop.connector is connector
    finally:
        if vault.resolveSecret(path) is not None:
            vault.deleteSecret(path)


def test_a_late_answer_of_a_replaced_endpoint_is_not_stored(ai, monkeypatch):
    """Finding 11: Alice's deployment gets a new endpoint while the old
    invoker's call is under way; the old answer is not stored."""
    api = ai
    assert _post_prediction(api, "alice").status_code == 200
    old = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
    old_prop = api.setup_ai.ai_inference_properties[_key(api, "alice", PREDICTION)]
    monkeypatch.setattr(
        api.setup_ai.AIModelInvoker, "invoke", lambda self, data: "old answer"
    )
    _post_deployment(api, "alice", "http://alice-model.invalid/v2")

    old_prop.update_value(old)

    assert _node(api, "alice", PREDICTION).propertyValue is None
    new_prop = api.setup_ai.ai_inference_properties[_key(api, "alice", PREDICTION)]
    assert new_prop is not old_prop


def test_a_property_saved_before_its_deployment_waits_for_it(ai):
    """Finding 13: Alice saves an inference property naming a deployment
    that does not exist yet; it is saved, and attached once the deployment
    is."""
    api = ai
    later = EX + "later-deployment"
    _post(
        api,
        "alice",
        "/ai_inference/property",
        {"uri": PREDICTION, "label": "alice's", "inferenceDeployment": {"uri": later}},
    )
    assert _key(api, "alice", PREDICTION) not in api.setup_ai.ai_inference_properties

    _post(
        api,
        "alice",
        "/ai_deployment/deployment",
        {"uri": later, "endpointUrl": "http://later.invalid/predict"},
    )

    prop = api.setup_ai.ai_inference_properties[_key(api, "alice", PREDICTION)]
    assert prop.connector is api.setup_ai.ai_model_invokers[_key(api, "alice", later)]


# Review round 2 of !22.


def test_a_missing_node_is_told_apart_from_an_unknown_class(fresh):
    """Findings 10 and 13: only a node that is not stored counts as missing
    (``NodeNotFound``); a stored node of a class the model does not know
    raises another error, so recovery does not forget it."""
    api = fresh
    alice = _in_graph(api, "alice")
    with pytest.raises(kg_connector_module.NodeNotFound):
        alice.load_node_by_uri(EX + "nothing-here")
    api.kg_service.dataset.graph(URIRef(api.workspaces["alice"])).add(
        (URIRef(NEW), URIRef(EX + "p"), URIRef(EX + "o"))
    )
    with pytest.raises(ValueError) as raised:
        alice.load_node_by_uri(NEW)
    assert not isinstance(raised.value, kg_connector_module.NodeNotFound)


def test_inputs_go_only_to_the_deployment_the_property_names(ai):
    """Finding 8: a poll of the old deployment's invoker, for a property
    that names another deployment in the read it acts on, calls no model."""
    api = ai
    assert _post_prediction(api, "alice").status_code == 200
    deployment = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
    prop = api.setup_ai.ai_inference_properties[_key(api, "alice", PREDICTION)]
    moved = AIInferenceProperty(
        uri=PREDICTION, inferenceDeployment={"uri": EX + "other-deployment"}
    )

    prop.update_value(deployment, node=moved)

    assert api.model_calls == []
    prop.update_value(deployment)  # the stored property names this one
    assert api.model_calls == [DEPLOYMENT]


def test_saving_an_inference_property_again_keeps_it_polled(ai):
    """Finding 14: Alice saves her inference property again on the same
    deployment; the new property invoker is the one attached to it."""
    api = ai
    for _ in range(2):
        assert _post_prediction(api, "alice").status_code == 200
    deployment = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
    prop = api.setup_ai.ai_inference_properties[_key(api, "alice", PREDICTION)]

    assert deployment._observers == {PREDICTION: prop}
    assert prop.connector is deployment


def test_a_connector_is_started_once_at_a_time(fresh, monkeypatch):
    """Finding 15: while a start of Alice's connector runs, or waits in the
    pool, another start of the same connector does nothing (round 3: a
    queued duplicate would stop the connection the first start made)."""
    api = fresh
    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
    key = _key(api, "alice", CONNECTION)
    connector = api.connectors.connections[key]
    _attempt_ended(connector)
    started = []
    monkeypatch.setattr(
        connector_mqtt.MQTTConnector, "start", lambda self, **kw: started.append(1)
    )

    with connector.start_lock:  # a start in progress
        api.connectors._start_connector_sync(key, connector)
    assert started == []
    api.connectors._start_connector_sync(key, connector)
    assert started == [1]

    pool = QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)
    for _ in range(2):  # a save and a default refresh
        api.connectors._start_connector(key, connector, async_start=True)
    assert len(pool.queued) == 1
    pool.drain()
    assert started == [1, 1]
    api.connectors._start_connector(key, connector, async_start=True)
    assert len(pool.queued) == 1  # free again once the start finished
    pool.drain()


# Refresh state per user and workspace (B2.5: BE-57, X-05).


def _refresh_running(api, user):
    response = api.client.get("/connections/refresh/status", headers=_auth(api, user))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == ("running" if body["running"] else "idle")
    return body["running"]


def _refresh(api, user, path, **params):
    return api.client.post(path, params=params, headers=_auth(api, user))


def _switch(api, user, workspace_name):
    response = api.client.post(
        "/ws/switch",
        params={"workspace_name": workspace_name},
        headers=_auth(api, user),
    )
    assert response.status_code == 200, response.text
    return response.json()["uri"].strip()


def _save_alices_connection(api):
    _in_graph(api, "alice").save_node(
        Connection(uri=CONNECTION, type="mqtt", host="alice.invalid", port=1883)
    )


@pytest.fixture
def held(fresh, monkeypatch):
    """Alice's bulk refresh in her workspace is held in its background task
    (``release`` lets it go); the route answers once the task has run, so it
    is posted in a thread of its own."""
    api = fresh
    endpoints = sys.modules["sindit.api.connection_endpoints"]
    _save_alices_connection(api)
    monkeypatch.setattr(FakeMQTTClient, "loop_forever", _broker_answers)
    started, release = threading.Event(), threading.Event()
    refresh = endpoints.initialize_connections_and_properties

    def held_refresh(**kwargs):
        if kwargs["kg_connector"].get_graph_uri() == api.workspaces["alice"]:
            started.set()
            release.wait(timeout=MEET_TIMEOUT)
        return refresh(**kwargs)

    monkeypatch.setattr(
        endpoints, "initialize_connections_and_properties", held_refresh
    )
    responses = []
    thread = threading.Thread(
        target=lambda: responses.append(
            TestClient(api.app).post(
                "/connections/refresh", headers=_auth(api, "alice")
            )
        )
    )
    thread.start()
    try:
        assert started.wait(timeout=MEET_TIMEOUT)
        yield api
    finally:
        release.set()
        thread.join(timeout=MEET_TIMEOUT)
    assert responses[0].status_code == 200, responses[0].text
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    connector.thread.join(timeout=MEET_TIMEOUT)  # the broker has answered
    assert _refresh_running(api, "alice") is False


def test_one_users_refresh_does_not_make_another_wait(held):
    """BE-57: while Alice's refresh runs, Bob's refresh starts (200, not 409)
    and his status is idle; only another refresh of Alice in her workspace
    answers 409, and her status is running until her refresh has ended."""
    api = held
    assert _refresh_running(api, "alice") is True
    assert _refresh_running(api, "bob") is False

    response = _refresh(api, "bob", "/connections/refresh")
    assert response.status_code == 200, response.text
    again = _refresh(api, "alice", "/connection/refresh", connection_uri=CONNECTION)
    assert again.status_code == 409, again.text


def test_a_refresh_does_not_make_the_same_user_wait_in_another_workspace(held):
    """BE-57: the state is per workspace too: Alice's refresh held in her
    workspace leaves her other workspace idle, and a refresh there starts;
    back in the first workspace her refresh is still running."""
    api = held
    home = api.workspaces["alice"].rsplit("/", 1)[1]
    try:
        assert _switch(api, "alice", "b25-other") != api.workspaces["alice"]
        assert _refresh_running(api, "alice") is False
        response = _refresh(api, "alice", "/connections/refresh")
        assert response.status_code == 200, response.text
    finally:
        assert _switch(api, "alice", home) == api.workspaces["alice"]
    assert _refresh_running(api, "alice") is True


@pytest.mark.parametrize(
    "path, parameter, uri",
    [
        ("/connection/refresh", "connection_uri", EX + "unknown"),
        ("/connection/refresh", "connection_uri", NEW),  # only in Bob's workspace
        ("/connection/refresh", "connection_uri", PROPERTY),  # not a connection
        ("/connection/refresh", "connection_uri", "not an IRI"),
        ("/property/refresh", "property_uri", EX + "unknown"),
        ("/property/refresh", "property_uri", NEW),
        ("/property/refresh", "property_uri", CONNECTION),  # not a property
    ],
)
def test_refreshing_an_unknown_uri_answers_404(
    fresh, monkeypatch, path, parameter, uri
):
    """X-05: a URI that is not a connection (or property) of the caller's
    workspace answers 404 before anything is queued, and leaves no refresh
    running. A URI that is no IRI answers 422 (BE-32)."""
    api = fresh
    endpoints = sys.modules["sindit.api.connection_endpoints"]
    _save_alices_connection(api)
    _in_graph(api, "alice").save_node(
        StreamingProperty(**_streaming_property("alice's"))
    )
    _in_graph(api, "bob").save_node(
        Connection(uri=NEW, type="mqtt", host="bob.invalid", port=1883)
    )
    queued = []
    for name in ("refresh_connection", "refresh_property"):
        monkeypatch.setattr(endpoints, name, lambda *a, **k: queued.append(a))

    response = _refresh(api, "alice", path, **{parameter: uri})

    assert response.status_code == (422 if uri == "not an IRI" else 404), response.text
    assert queued == []
    assert _refresh_running(api, "alice") is False


def test_the_status_stays_running_until_the_queued_start_has_ended(fresh, monkeypatch):
    """X-05: a refresh queues its connection's start in the pool and answers;
    the status stays running until that start has ended, so a client polling
    it then reads the start's outcome."""
    api = fresh
    _save_alices_connection(api)
    pool = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)
    connecting, refuse = threading.Event(), threading.Event()

    def slow_refusal(self, host, port, keepalive):
        connecting.set()
        refuse.wait(timeout=MEET_TIMEOUT)
        raise ConnectionRefusedError("broker unreachable")

    monkeypatch.setattr(FakeMQTTClient, "connect", slow_refusal)
    try:
        response = _refresh(
            api, "alice", "/connection/refresh", connection_uri=CONNECTION
        )
        assert response.status_code == 200, response.text
        assert connecting.wait(timeout=MEET_TIMEOUT)
        assert _refresh_running(api, "alice") is True
    finally:
        refuse.set()
        pool.shutdown(wait=True)

    assert _refresh_running(api, "alice") is False
    assert _node(api, "alice", CONNECTION).isConnected is False


def test_the_status_stays_running_until_the_broker_has_answered(fresh, monkeypatch):
    """Round 1, finding 1: an MQTT start returns once its network loop runs;
    the broker's answer, and the status it writes, come later. The refresh
    is running until then."""
    api = fresh
    _save_alices_connection(api)
    answer = threading.Event()

    def late_answer(self):
        answer.wait(timeout=MEET_TIMEOUT)
        _broker_answers(self)

    monkeypatch.setattr(FakeMQTTClient, "loop_forever", late_answer)
    response = _refresh(api, "alice", "/connection/refresh", connection_uri=CONNECTION)
    assert response.status_code == 200, response.text
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    try:
        assert _refresh_running(api, "alice") is True
        assert _node(api, "alice", CONNECTION).isConnected is None
    finally:
        answer.set()
        connector.thread.join(timeout=MEET_TIMEOUT)

    assert _refresh_running(api, "alice") is False
    assert _node(api, "alice", CONNECTION).isConnected is True


def test_a_refresh_waits_for_the_start_already_queued(fresh, monkeypatch):
    """Round 1, finding 2: a saved connection's start waits in the pool; a
    refresh without replace does not start it a second time, and is running
    until that queued start has ended."""
    api = fresh
    monkeypatch.setattr(FakeMQTTClient, "loop_forever", _broker_answers)
    pool = QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)
    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
    assert len(pool.queued) == 1

    response = _refresh(api, "alice", "/connection/refresh", connection_uri=CONNECTION)
    assert response.status_code == 200, response.text
    assert len(pool.queued) == 1  # not started twice
    assert _refresh_running(api, "alice") is True

    pool.drain()
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    connector.thread.join(timeout=MEET_TIMEOUT)
    assert _refresh_running(api, "alice") is False
    assert _node(api, "alice", CONNECTION).isConnected is True


def test_a_property_refresh_waits_for_the_update_already_queued(fresh, monkeypatch):
    """Round 1, finding 2, for properties: a saved property's update waits
    in the pool; a refresh without replace leaves it to that update, and is
    running until it has ended."""
    api = fresh
    monkeypatch.setattr(FakeMQTTClient, "loop_forever", _broker_answers)
    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
    pool = QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)
    _post(api, "alice", "/kg/streaming_property", _streaming_property("alice's"))
    assert len(pool.queued) == 1

    response = _refresh(api, "alice", "/property/refresh", property_uri=PROPERTY)
    assert response.status_code == 200, response.text
    assert len(pool.queued) == 1
    assert _refresh_running(api, "alice") is True

    pool.drain()
    assert _refresh_running(api, "alice") is False
    assert _key(api, "alice", PROPERTY) in api.connectors.properties


def test_a_refused_connection_is_not_connected_when_the_refresh_ends(
    fresh, monkeypatch
):
    """Round 2, finding 1: paho reports a refused connection (CONNACK with a
    failure code) through ``on_connect`` too. The refresh ends with the
    connection not connected, and nothing is subscribed."""
    api = fresh
    _save_alices_connection(api)
    _in_graph(api, "alice").save_node(
        StreamingProperty(**_streaming_property("alice's"))
    )
    refused = ReasonCode(PacketTypes.CONNACK, "Not authorized")

    def refusal(client):
        client.on_connect(client, None, None, refused, None)

    monkeypatch.setattr(FakeMQTTClient, "loop_forever", refusal)

    response = _refresh(api, "alice", "/connections/refresh")
    assert response.status_code == 200, response.text
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    connector.thread.join(timeout=MEET_TIMEOUT)

    assert _refresh_running(api, "alice") is False
    assert _node(api, "alice", CONNECTION).isConnected is False
    assert connector.client.subscribed == []


def test_a_refresh_during_the_handshake_waits_for_it(fresh, monkeypatch):
    """Round 2, finding 2: Alice's connection started, the broker has not
    answered yet. A default refresh neither stops nor restarts it, and is
    running until the broker's answer has been written."""
    api = fresh
    connects = []
    connect = FakeMQTTClient.connect

    def counted(self, host, port, keepalive):
        connects.append(host)
        return connect(self, host, port, keepalive)

    monkeypatch.setattr(FakeMQTTClient, "connect", counted)
    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    assert connects == ["alice.invalid"]

    response = _refresh(api, "alice", "/connection/refresh", connection_uri=CONNECTION)
    assert response.status_code == 200, response.text
    assert connects == ["alice.invalid"]  # not restarted
    assert api.connectors.connections[_key(api, "alice", CONNECTION)] is connector
    assert _refresh_running(api, "alice") is True

    _broker_answers(connector.client)
    assert _refresh_running(api, "alice") is False
    assert _node(api, "alice", CONNECTION).isConnected is True


def test_a_refresh_waits_for_a_connection_update_under_way(fresh, monkeypatch):
    """Round 2, finding 2: while a save of Alice's connection builds its
    connector, a default refresh leaves the connection to that save and is
    running until the save's start has ended."""
    api = fresh
    monkeypatch.setattr(FakeMQTTClient, "loop_forever", _broker_answers)
    _save_alices_connection(api)
    building, build = threading.Event(), threading.Event()
    create = api.connectors.create_connector

    def slow_create(*args, **kwargs):
        building.set()
        build.wait(timeout=MEET_TIMEOUT)
        return create(*args, **kwargs)

    monkeypatch.setattr(api.connectors, "create_connector", slow_create)
    responses = []
    thread = threading.Thread(
        target=lambda: responses.append(
            TestClient(api.app).post(
                "/kg/connection",
                params={"overwrite": "true"},
                json=_mqtt_connection("alice.invalid"),
                headers=_auth(api, "alice"),
            )
        )
    )
    thread.start()
    try:
        assert building.wait(timeout=MEET_TIMEOUT)
        response = _refresh(
            api, "alice", "/connection/refresh", connection_uri=CONNECTION
        )
        assert response.status_code == 200, response.text
        assert _refresh_running(api, "alice") is True
    finally:
        build.set()
        thread.join(timeout=MEET_TIMEOUT)

    assert responses[0].status_code == 200, responses[0].text
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    connector.thread.join(timeout=MEET_TIMEOUT)
    assert _refresh_running(api, "alice") is False
    assert _node(api, "alice", CONNECTION).isConnected is True


def test_a_refresh_waits_for_a_newer_save_while_an_older_one_runs(
    fresh, monkeypatch, unordered_writes
):
    """Round 3, finding 2: save A of Alice's connection is still building
    when save B installs and starts its connector; B's broker has not
    answered yet. A default refresh (A still holds its ticket) is running
    until B's answer has been written, also after A has ended."""
    api = fresh
    _save_alices_connection(api)
    answer = threading.Event()

    def late_answer(self):
        answer.wait(timeout=MEET_TIMEOUT)
        _broker_answers(self)

    monkeypatch.setattr(FakeMQTTClient, "loop_forever", late_answer)
    building, build = threading.Event(), threading.Event()
    create = api.connectors.create_connector

    def first_create_waits(*args, **kwargs):
        if not building.is_set():
            building.set()
            build.wait(timeout=MEET_TIMEOUT)
        return create(*args, **kwargs)

    monkeypatch.setattr(api.connectors, "create_connector", first_create_waits)
    responses = []
    save_a = threading.Thread(
        target=lambda: responses.append(
            TestClient(api.app).post(
                "/kg/connection",
                params={"overwrite": "true"},
                json=_mqtt_connection("alice.invalid"),
                headers=_auth(api, "alice"),
            )
        )
    )
    save_a.start()
    try:
        assert building.wait(timeout=MEET_TIMEOUT)
        _post(
            api,
            "alice",
            "/kg/connection",
            _mqtt_connection("alice.invalid"),
            overwrite=True,
        )
        connector_b = api.connectors.connections[_key(api, "alice", CONNECTION)]

        response = _refresh(
            api, "alice", "/connection/refresh", connection_uri=CONNECTION
        )
        assert response.status_code == 200, response.text
        assert _refresh_running(api, "alice") is True
    finally:
        build.set()
        save_a.join(timeout=MEET_TIMEOUT)
    assert responses[0].status_code == 200, responses[0].text
    assert _refresh_running(api, "alice") is True  # B has no answer yet

    answer.set()
    connector_b.thread.join(timeout=MEET_TIMEOUT)
    assert _refresh_running(api, "alice") is False
    assert _node(api, "alice", CONNECTION).isConnected is True


# Connections start at startup (B7.1)


def _store_connection_and_property(api, user):
    """``user``'s workspace stores an MQTT connection to ``<user>.invalid``
    and a streaming property on it, with the SINDIT ontology the bulk loading
    finds properties through (in GraphDB it is preloaded)."""
    api.kg_service.dataset.parse(
        Path(__file__).parents[2] / "GraphDB" / "graph_model" / "SINDITKG.ttl",
        format="turtle",
    )
    kg = _in_graph(api, user)
    kg.save_node(
        Connection(uri=CONNECTION, type="mqtt", host=f"{user}.invalid", port=1883)
    )
    kg.save_node(StreamingProperty(**_streaming_property(f"{user}'s")))


def _startup_loading_ended(api, user):
    load = api.connectors.startup_loading(api.workspaces[user])
    assert load is not None
    load.result(timeout=MEET_TIMEOUT)


def _started(api, user):
    """``user``'s connector, running with ``user``'s property attached."""
    connector = api.connectors.connections[_key(api, user, CONNECTION)]
    connector.thread.join(timeout=MEET_TIMEOUT)  # the broker has answered
    assert connector.host == f"{user}.invalid"
    assert api.connectors.properties[_key(api, user, PROPERTY)].connector is connector
    # Subscribed when attached and on the broker's answer, whichever is first.
    assert set(connector.client.subscribed) == {TOPIC}
    assert _node(api, user, CONNECTION).isConnected is True
    return connector


def test_every_stored_workspace_starts_its_connections_at_startup(fresh, monkeypatch):
    """B7.1: after a restart, Alice's and Bob's connections and properties
    run without any request of theirs, each in its own workspace."""
    api = fresh
    monkeypatch.setattr(FakeMQTTClient, "loop_forever", _broker_answers)
    for user in USERS:
        _store_connection_and_property(api, user)

    with TestClient(api.app):  # running: shutdown stops the connectors (B7.3)
        for user in USERS:
            _startup_loading_ended(api, user)

        for user in USERS:
            _started(api, user)


def _loop_until_disconnected(monkeypatch):
    """Fake MQTT clients whose network loop delivers the broker's acceptance
    and runs until ``disconnect`` (``client.disconnected``), as paho's does
    while connected; ``client.connects`` counts the connects."""
    real_init, real_connect = FakeMQTTClient.__init__, FakeMQTTClient.connect

    def init(client, *args, **kwargs):
        real_init(client, *args, **kwargs)
        client.disconnected = threading.Event()
        client.connects = 0

    def connect(client, *args):
        real_connect(client, *args)
        client.connects += 1
        client.disconnected.clear()  # a stop before the start disconnected

    def loop_until_disconnected(client):
        _broker_answers(client)
        client.disconnected.wait(timeout=MEET_TIMEOUT)

    monkeypatch.setattr(FakeMQTTClient, "__init__", init)
    monkeypatch.setattr(FakeMQTTClient, "connect", connect)
    monkeypatch.setattr(FakeMQTTClient, "loop_forever", loop_until_disconnected)
    monkeypatch.setattr(
        FakeMQTTClient, "disconnect", lambda client: client.disconnected.set()
    )


def test_the_app_shutdown_stops_connectors_started_after_a_first_start(
    fresh, monkeypatch
):
    """B7.3: no workspace has a connection at startup; Alice's MQTT
    connection is created and started by her requests. The app's shutdown
    stops it through its own ``stop`` (the client disconnects and the network
    loop ends), writes no status, and leaves no non-daemon thread of it."""
    api = fresh
    _loop_until_disconnected(monkeypatch)

    with TestClient(api.app):
        for user in USERS:
            _startup_loading_ended(api, user)
        _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
        _post(api, "alice", "/kg/streaming_property", _streaming_property("alice's"))
        connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
        assert connector.handshake.result(timeout=MEET_TIMEOUT) is None
        assert connector.thread.is_alive()
        assert connector.thread.daemon

    assert connector.client.disconnected.is_set()
    connector.thread.join(timeout=MEET_TIMEOUT)
    assert not connector.thread.is_alive()
    assert _node(api, "alice", CONNECTION).isConnected is True


def test_a_start_queued_at_shutdown_starts_nothing(fresh, monkeypatch):
    """!77 round 2: a connector start still queued when the app shuts down
    does not run afterwards; the next app start allows starts again."""
    api = fresh
    _loop_until_disconnected(monkeypatch)
    pool = QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)

    with TestClient(api.app):
        _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
        connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    pool.drain()

    assert connector.client.connects == 0
    assert connector.thread is None

    with TestClient(api.app):
        _refresh(api, "alice", "/connection/refresh", connection_uri=CONNECTION)
        pool.drain()
        running = api.connectors.connections[_key(api, "alice", CONNECTION)]
        assert running.handshake.result(timeout=MEET_TIMEOUT) is None
        assert running.thread.is_alive()


@pytest.mark.parametrize("restarted", [False, True])
def test_a_start_under_way_at_shutdown_is_stopped_when_it_returns(
    fresh, monkeypatch, restarted
):
    """!77 rounds 2 and 3: a start that is connecting when the app shuts
    down connects after the shutdown's stop; its connector is stopped again
    when the start returns, also when the app has started again meanwhile,
    and writes no status."""
    api = fresh
    _loop_until_disconnected(monkeypatch)
    pool = QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)
    connecting, connect = threading.Event(), threading.Event()
    counted_connect = FakeMQTTClient.connect

    def slow_connect(client, *args):
        connecting.set()
        assert connect.wait(timeout=MEET_TIMEOUT)
        counted_connect(client, *args)

    with TestClient(api.app):
        _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
        connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
        monkeypatch.setattr(FakeMQTTClient, "connect", slow_connect)
        start = threading.Thread(target=pool.drain, daemon=True)
        start.start()
        assert connecting.wait(timeout=MEET_TIMEOUT)
    assert _key(api, "alice", CONNECTION) not in api.connectors.connections

    with contextlib.ExitStack() as app:
        if restarted:
            app.enter_context(TestClient(api.app))
        connect.set()
        start.join(timeout=MEET_TIMEOUT)

        assert not start.is_alive()
        assert connector.client.connects == 1
        assert connector.client.disconnected.is_set()
        connector.thread.join(timeout=MEET_TIMEOUT)
        assert not connector.thread.is_alive()
        assert _node(api, "alice", CONNECTION).isConnected is not False


@pytest.mark.parametrize(
    "teardown", ["replace", "failed replacement", "delete", "shutdown"]
)
def test_a_retired_connector_stops_when_a_property_cleanup_raises(
    fresh, monkeypatch, caplog, teardown
):
    """B7.4: Alice's MQTT connection runs with her property, whose cleanup
    raises when the connector is replaced (new settings), torn down because
    its replacement cannot be built (a secret not in her vault), deleted, or
    stopped at the app's shutdown. The old connector, no longer registered,
    still disconnects from its broker; the request still fails (the shutdown
    logs the error)."""
    api = fresh
    _loop_until_disconnected(monkeypatch)

    cleanups = []

    def raising_cleanup():
        cleanups.append(teardown)
        raise RuntimeError("property cleanup failed")

    with caplog.at_level(logging.ERROR), contextlib.ExitStack() as app:
        if teardown == "shutdown":
            app.enter_context(TestClient(api.app))
            for user in USERS:
                _startup_loading_ended(api, user)
        _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
        _post(api, "alice", "/kg/streaming_property", _streaming_property("alice's"))
        old = api.connectors.connections[_key(api, "alice", CONNECTION)]
        assert old.handshake.result(timeout=MEET_TIMEOUT) is None
        prop = api.connectors.properties[_key(api, "alice", PROPERTY)]
        assert prop.connector is old
        monkeypatch.setattr(prop, "cleanup", raising_cleanup)

        if teardown == "replace":
            body = _mqtt_connection("alice-new.invalid")
        elif teardown == "failed replacement":
            body = _mqtt_connection(
                "alice.invalid", username="sensor", passwordPath="b74/not-stored"
            )
        if teardown in ("replace", "failed replacement"):
            response = api.client.post(
                "/kg/connection",
                json=body,
                params={"overwrite": "true"},
                headers=_auth(api, "alice"),
            )
        elif teardown == "delete":
            response = api.client.delete(
                "/kg/node", params={"node_uri": CONNECTION}, headers=_auth(api, "alice")
            )
        if teardown != "shutdown":
            # The cleanup's error still reaches the caller, as before.
            assert response.status_code == 500

    assert cleanups == [teardown]
    if teardown == "shutdown":
        assert any(
            record.getMessage().startswith(
                f"Could not stop connector {node_ref(CONNECTION)}"
            )
            and "RuntimeError" in record.getMessage()
            for record in caplog.records
        )
    assert api.connectors.connections.get(_key(api, "alice", CONNECTION)) is not old
    assert old.client.disconnected.is_set()
    old.thread.join(timeout=MEET_TIMEOUT)
    assert not old.thread.is_alive()


def test_a_workspace_failing_at_startup_does_not_stop_the_others(
    fresh, monkeypatch, caplog
):
    """B7.1: Alice's nodes cannot be read at startup (GraphDB error). Bob's
    connection still starts; Alice's is left to her refresh, and the log
    names her account by its reference only."""
    api = fresh
    monkeypatch.setattr(FakeMQTTClient, "loop_forever", _broker_answers)
    for user in USERS:
        _store_connection_and_property(api, user)
    real = api.kg_service.graph_query
    alice_graph = api.workspaces["alice"]

    def failing_in_one_graph(query, accept):
        if alice_graph in query:
            raise GraphDBQueryError("GraphDB said something internal")
        return real(query, accept)

    monkeypatch.setattr(api.kg_service, "graph_query", failing_in_one_graph)

    # The app runs until the end: after its shutdown no connector starts.
    with caplog.at_level(logging.INFO), TestClient(api.app):
        for user in USERS:
            _startup_loading_ended(api, user)

        _started(api, "bob")
        assert _key(api, "alice", CONNECTION) not in api.connectors.connections
        failures = [
            r.getMessage() for r in caplog.records if "startup" in r.getMessage()
        ]
        assert any(account_ref("alice") in line for line in failures), failures
        assert not any("alice" in line for line in caplog.messages)
        assert "something internal" not in caplog.text

        monkeypatch.setattr(api.kg_service, "graph_query", real)
        response = _refresh(api, "alice", "/connections/refresh")
        assert response.status_code == 200, response.text
        _started(api, "alice")


def test_a_refresh_during_the_startup_loading_does_not_start_twice(fresh, monkeypatch):
    """B7.1: Alice signs in while the startup loading of her workspace is
    starting her connection (the broker is being reached). Her refresh
    answers 200 and is running; it runs once the loading has returned, and
    finds the connection running: it is started once, with one connector."""
    api = fresh
    monkeypatch.setattr(FakeMQTTClient, "loop_forever", _broker_answers)
    _store_connection_and_property(api, "alice")
    connects, connecting, reach = [], threading.Event(), threading.Event()
    connect = FakeMQTTClient.connect

    def held(self, host, port, keepalive):
        connects.append(host)
        connecting.set()
        reach.wait(timeout=MEET_TIMEOUT)
        return connect(self, host, port, keepalive)

    monkeypatch.setattr(FakeMQTTClient, "connect", held)
    endpoints = sys.modules["sindit.api.connection_endpoints"]
    refresh = endpoints.initialize_connections_and_properties
    loading_ended_first = []

    def recorded(**kwargs):
        load = api.connectors.startup_loading(api.workspaces["alice"])
        loading_ended_first.append(load.done())
        return refresh(**kwargs)

    monkeypatch.setattr(endpoints, "initialize_connections_and_properties", recorded)
    responses = []
    signing_in = threading.Thread(
        target=lambda: responses.append(
            TestClient(api.app).post(
                "/connections/refresh", headers=_auth(api, "alice")
            )
        )
    )

    with TestClient(api.app):
        assert connecting.wait(timeout=MEET_TIMEOUT)
        signing_in.start()
        try:
            deadline = time.monotonic() + MEET_TIMEOUT
            while not _refresh_running(api, "alice"):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert loading_ended_first == []  # waits for the loading
        finally:
            reach.set()
            signing_in.join(timeout=MEET_TIMEOUT)
        _startup_loading_ended(api, "alice")

        assert responses[0].status_code == 200, responses[0].text
        assert loading_ended_first == [True]
        connector = _started(api, "alice")
        assert connects == ["alice.invalid"]
        key = _key(api, "alice", CONNECTION)
        assert api.connectors.connections[key] is connector
        assert _refresh_running(api, "alice") is False


def test_a_refresh_does_not_restart_a_connection_accepted_after_its_check(
    fresh, monkeypatch
):
    """!72 round 1, finding 1: a default refresh finds Alice's connection
    not connected yet (the broker has not answered); the broker accepts it
    before the refresh reserves a start. The refresh does not restart it."""
    api = fresh
    connects = []
    connect = FakeMQTTClient.connect

    def counted(self, host, port, keepalive):
        connects.append(host)
        return connect(self, host, port, keepalive)

    monkeypatch.setattr(FakeMQTTClient, "connect", counted)
    _post(api, "alice", "/kg/connection", _mqtt_connection("alice.invalid"))
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    start = api.connectors._start_connector

    def accepted_first(*args, **kwargs):
        _broker_answers(connector.client)  # between the check and the start
        return start(*args, **kwargs)

    monkeypatch.setattr(api.connectors, "_start_connector", accepted_first)
    response = _refresh(api, "alice", "/connection/refresh", connection_uri=CONNECTION)
    assert response.status_code == 200, response.text

    assert connects == ["alice.invalid"]
    assert api.connectors.connections[_key(api, "alice", CONNECTION)] is connector
    assert connector.is_connected
    assert _refresh_running(api, "alice") is False


def test_the_loading_finds_every_node_when_one_is_deleted_between_pages(fresh):
    """!72 round 1, finding 2: a connection of the first page is deleted
    after that page is read; the next page still has every later one."""
    api = fresh
    kg = _in_graph(api, "alice")
    uris = [EX + f"connection-{i}" for i in range(5)]
    for uri in uris:
        kg.save_node(Connection(uri=uri, type="mqtt", host="alice.invalid", port=1883))

    read = []
    for node in api.connectors._iter_nodes_by_class(Connection.CLASS_URI, 2, kg):
        read.append(str(node.uri))
        if len(read) == 2:
            kg.delete_node(uris[0])

    assert read == uris


def test_the_startup_loading_stops_at_shutdown(fresh):
    """!72 round 1, finding 4: once ``stop`` is set, the loading reads and
    starts nothing more; its loading future cannot be cancelled by a refresh
    that stops waiting (finding 3)."""
    api = fresh
    _store_connection_and_property(api, "alice")
    kg = _in_graph(api, "alice")
    stop = threading.Event()
    stop.set()
    loads = api.connectors.plan_startup_loading([kg.get_graph_uri()])
    assert not loads[kg.get_graph_uri()].cancel()

    api.connectors.start_all_connections([("alice", kg)], stop=stop, loads=loads)
    api.connectors.initialize_connections_and_properties(
        replace=False, username="alice", kg_connector=kg, stop=stop
    )

    assert loads[kg.get_graph_uri()].done()
    assert _key(api, "alice", CONNECTION) not in api.connectors.connections
    assert _key(api, "alice", PROPERTY) not in api.connectors.properties


class _PagedWorkspace:
    """A workspace graph read page by page. The first page of ``held_class``
    is full (another would follow) and is returned only once ``release`` is
    set; any other page has one node (the last page)."""

    def __init__(self, name, held_class=None):
        self.graph = EX + f"graph-{name}"
        self.held_class = held_class
        self.reads = []
        self.reading = threading.Event()
        self.release = threading.Event()

    def get_graph_uri(self):
        return self.graph

    def load_nodes_by_class_after(self, class_uri, after="", limit=50):
        self.reads.append((class_uri, after))
        count = 1
        if class_uri == self.held_class and not after:
            self.reading.set()
            if not self.release.wait(timeout=MEET_TIMEOUT):
                raise TimeoutError("page read never released")
            count = limit
        uris = [f"{self.graph}/{len(self.reads)}-{i}" for i in range(count)]
        return [types.SimpleNamespace(uri=uri) for uri in uris], uris


@pytest.mark.parametrize(
    "held", [Connection.CLASS_URI, AbstractAssetProperty.CLASS_URI]
)
def test_a_shutdown_during_a_startup_page_read_stops_the_loading(
    fresh, monkeypatch, caplog, held
):
    """B7.2: the app shuts down while the startup loading of Alice's
    workspace waits for GraphDB to return a page of connections (or, after
    the connections, of properties). Once that read returns, none of its
    nodes is updated, no further page is read, Bob's workspace (not begun,
    one workspace at a time) is skipped, and the loading returns."""
    api = fresh
    monkeypatch.setattr(api.connectors, "STARTUP_WORKERS", 1)
    updated = {"connections": [], "properties": []}

    def recorder(kind):
        def update(node, **kwargs):
            updated[kind].append(node.uri)
            return object()

        return update

    monkeypatch.setattr(
        api.connectors, "update_connection_node", recorder("connections")
    )
    monkeypatch.setattr(api.connectors, "update_property_node", recorder("properties"))
    entered = []
    initialize = api.connectors.initialize_connections_and_properties

    def recorded(**kwargs):
        entered.append(kwargs["kg_connector"].get_graph_uri())
        return initialize(**kwargs)

    monkeypatch.setattr(
        api.connectors, "initialize_connections_and_properties", recorded
    )
    alice, bob = _PagedWorkspace("alice", held), _PagedWorkspace("bob")
    loads = api.connectors.plan_startup_loading([alice.graph, bob.graph])
    stop, returned = threading.Event(), threading.Event()

    def start_all():
        api.connectors.start_all_connections(
            [("alice", alice), ("bob", bob)], stop=stop, loads=loads
        )
        returned.set()  # not reached if it raised

    loading = threading.Thread(target=start_all, daemon=True)

    with caplog.at_level(logging.DEBUG):
        loading.start()
        try:
            assert alice.reading.wait(timeout=MEET_TIMEOUT)
            stop.set()  # the shutdown event
        finally:
            alice.release.set()
            loading.join(timeout=MEET_TIMEOUT)

    assert not loading.is_alive()
    assert returned.is_set()
    assert all(load.done() for load in loads.values())
    assert entered == [alice.graph]  # Bob's workspace is skipped
    assert alice.reads[-1] == (held, "")  # no page after the held one
    assert bob.reads == []
    assert updated["properties"] == []
    if held == Connection.CLASS_URI:
        assert alice.reads == [(Connection.CLASS_URI, "")]
        assert updated["connections"] == []
    else:  # the connections were loaded before the shutdown
        assert alice.reads == [(Connection.CLASS_URI, ""), (held, "")]
        assert updated["connections"] == [f"{alice.graph}/1-0"]
    assert "not started" not in caplog.text


# Blocking calls (BE-24)

# Routes that stay async: they do no blocking I/O (their dependencies run in
# the thread pool).
ASYNC_ROUTES = {
    "/health/live",
    "/users/me/",
    "/connections/refresh",
    "/connections/refresh/status",
    "/ai_inference/refresh",
}


def _health_route(api):
    """GET /health/live on the test app (run_sindit.py adds it to the real
    one)."""
    from sindit.api import health_endpoints

    if not any(getattr(r, "path", None) == "/health/live" for r in api.app.routes):
        api.app.add_api_route(
            "/health/live", health_endpoints.get_live_status, status_code=204
        )


def _async_routes(source):
    """The paths of the ``async def`` routes declared in ``source``."""
    import ast

    paths = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.AsyncFunctionDef):
            for decorator in node.decorator_list:
                if (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and isinstance(decorator.func.value, ast.Name)
                    and decorator.func.value.id == "app"
                ):
                    paths.add(decorator.args[0].value)
    return paths


def test_routes_and_dependencies_with_blocking_calls_are_not_async(api):
    """FastAPI runs ``def`` routes and dependencies in its thread pool, and
    ``async def`` ones on the event loop that serves every request. Read
    from the source of every API module, also those this test's app does not
    load."""
    from sindit.api import authentication_endpoints as auth

    api_modules = Path(kg_connector_module.__file__).parents[1] / "api"
    async_routes = set()
    for module in api_modules.glob("*.py"):
        async_routes |= _async_routes(module.read_text())
    assert "/health/live" in async_routes  # the check finds async routes
    assert async_routes <= ASYNC_ROUTES
    for dependency in (
        auth.get_current_user,
        auth.get_request_workspace,
        auth.get_current_active_user,
        auth.login_for_access_token,
    ):
        assert not inspect.iscoroutinefunction(dependency), dependency


@pytest.mark.parametrize("path", READS)
def test_a_slow_graphdb_query_does_not_block_a_health_request(fresh, monkeypatch, path):
    """While one request waits for GraphDB, another is answered."""
    api = fresh
    _seed(api)
    _health_route(api)
    entered, release = threading.Event(), threading.Event()
    query = api.kg_service.graph_query

    def slow(*args):
        entered.set()
        release.wait(timeout=4 * MEET_TIMEOUT)
        return query(*args)

    monkeypatch.setattr(api.kg_service, "graph_query", slow)
    # One event loop serves every request, as uvicorn's does.
    with TestClient(api.app) as client, ThreadPoolExecutor(2) as pool:
        read = pool.submit(
            client.get,
            path,
            params=_read_params(path, "alice"),
            headers=_auth(api, "alice"),
        )
        try:
            assert entered.wait(MEET_TIMEOUT)
            health = pool.submit(client.get, "/health/live")
            assert health.result(timeout=MEET_TIMEOUT).status_code == 204
            assert not read.done()
        finally:
            release.set()
        response = read.result(timeout=4 * MEET_TIMEOUT)
        assert response.status_code == 200, response.text


def test_a_slow_stream_query_leaves_the_event_loop_free(fresh):
    """/kg/stream polls the node in the thread pool."""
    entered, release = threading.Event(), threading.Event()

    class SlowKG:
        def load_node_by_uri(self, uri):
            entered.set()
            release.wait(timeout=MEET_TIMEOUT)
            return types.SimpleNamespace(
                propertyValueTimestamp=1, model_dump_json=lambda indent: "{}"
            )

    async def first_chunk():
        chunks = fresh.kg_endpoints.get_streaming_property(SlowKG(), NODE)
        task = asyncio.ensure_future(chunks.__anext__())
        try:
            # This coroutine runs while the query waits.
            assert await asyncio.to_thread(entered.wait, MEET_TIMEOUT)
            assert not task.done()
        finally:
            release.set()
        chunk = await task
        await chunks.aclose()
        return chunk

    assert asyncio.run(first_chunk()) == "{}\n"


def test_concurrent_keycloak_logins_each_get_their_own_user(monkeypatch):
    """Token checks run in worker threads at the same time; python-keycloak's
    ``userinfo`` sets the bearer token on its client's shared headers, so
    each thread has its own client."""
    import sindit.authentication.keycloak as keycloak

    class HeaderSettingOpenID:
        """Sends ``userinfo`` with the bearer token set on its headers, as
        ``KeycloakOpenID`` does; both calls are in flight together."""

        meet = threading.Barrier(len(USERS), timeout=MEET_TIMEOUT)

        def __init__(self, **settings):
            self.headers = {}

        def userinfo(self, token):
            self.headers["Authorization"] = token
            self.meet.wait()
            return {"preferred_username": self.headers.pop("Authorization")}

    for name in ("SERVER_URL", "CLIENT_ID", "REALM", "CLIENT_SECRET"):
        monkeypatch.setenv(f"KEYCLOAK_{name}", "test")
    monkeypatch.setattr(keycloak, "KeycloakOpenID", HeaderSettingOpenID)
    service = keycloak.KeycloakAuthService()

    with ThreadPoolExecutor(len(USERS)) as pool:
        users = list(pool.map(service.verify_token, USERS))

    assert [user.username for user in users] == list(USERS)


@pytest.fixture
def held_write(fresh, monkeypatch):
    """Alice's ``POST /kg/node`` held in its first GraphDB update; yields
    the GraphDB calls since it was held, the client, a pool for more
    requests, and ``release`` (which also checks the held write's answer)."""
    api = fresh
    _seed(api)
    entered, release = threading.Event(), threading.Event()
    query, update = api.kg_service.graph_query, api.kg_service.graph_update
    calls = []

    def recorded_query(*args):
        calls.append("query")
        return query(*args)

    def held_update(*args):
        calls.append("update")
        if not entered.is_set():
            entered.set()
            release.wait(timeout=4 * MEET_TIMEOUT)
        return update(*args)

    monkeypatch.setattr(api.kg_service, "graph_query", recorded_query)
    monkeypatch.setattr(api.kg_service, "graph_update", held_update)
    with TestClient(api.app) as client, ThreadPoolExecutor(16) as pool:
        write = pool.submit(
            client.post,
            "/kg/node",
            json={"uri": NODE, "label": "alice's new label"},
            headers=_auth(api, "alice"),
        )

        def released():
            release.set()
            response = write.result(timeout=4 * MEET_TIMEOUT)
            assert response.status_code == 200, response.text

        try:
            assert entered.wait(MEET_TIMEOUT)
            calls.clear()
            yield types.SimpleNamespace(
                calls=calls, client=client, pool=pool, release=released
            )
        finally:
            if not release.is_set():
                released()


def test_writes_in_one_workspace_run_one_at_a_time(held_write, fresh):
    """A delete of the node Alice is saving waits until the save has ended,
    so the node ends deleted, not half saved."""
    held = held_write
    delete = held.pool.submit(
        held.client.delete,
        "/kg/node",
        params={"node_uri": NODE},
        headers=_auth(fresh, "alice"),
    )
    with pytest.raises(TimeoutError):
        delete.result(timeout=0.5)
    assert held.calls == []

    held.release()
    assert delete.result(timeout=MEET_TIMEOUT).status_code == 200
    with pytest.raises(kg_connector_module.NodeNotFound):
        _in_graph(fresh, "alice").load_node_by_uri(NODE)


def test_writes_waiting_for_a_workspace_hold_no_worker_thread(held_write, fresh):
    """Alice's writes queued behind her held one wait on the event loop:
    Bob's read still gets a worker thread, with only four in the pool."""
    import anyio

    held = held_write

    def four_threads():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 4

    held.client.portal.call(four_threads)
    waiting = [
        held.pool.submit(
            held.client.post,
            "/kg/node",
            json={"uri": NODE, "label": f"alice's label {n}"},
            headers=_auth(fresh, "alice"),
        )
        for n in range(6)
    ]
    time.sleep(0.5)  # they reach the lock

    read = held.pool.submit(
        held.client.get,
        "/kg/node",
        params={"node_uri": NODE},
        headers=_auth(fresh, "bob"),
    )
    try:
        assert read.result(timeout=MEET_TIMEOUT).status_code == 200
        assert not any(write.done() for write in waiting)
    finally:
        held.release()
    for write in waiting:
        assert write.result(timeout=MEET_TIMEOUT).status_code == 200


def test_a_write_in_another_workspace_is_not_held(held_write, fresh):
    held = held_write
    delete = held.pool.submit(
        held.client.delete,
        "/kg/node",
        params={"node_uri": NODE},
        headers=_auth(fresh, "bob"),
    )
    assert delete.result(timeout=MEET_TIMEOUT).status_code == 200
    with pytest.raises(kg_connector_module.NodeNotFound):
        _in_graph(fresh, "bob").load_node_by_uri(NODE)


# Routes that change a workspace's graph or runtimes (workspace_writes.py).
WRITE_ROUTES = {
    ("DELETE", "/kg/node"),
    ("POST", "/kg/node"),
    ("POST", "/kg/sindit_kg"),
    ("POST", "/kg/asset"),
    ("POST", "/kg/connection"),
    ("POST", "/kg/asset_property"),
    ("POST", "/kg/database_property"),
    ("POST", "/kg/streaming_property"),
    ("POST", "/kg/timeseries_property"),
    ("POST", "/kg/file"),
    ("POST", "/kg/s3_object"),
    ("POST", "/kg/property_collection"),
    ("POST", "/kg/relationship"),
    ("DELETE", "/kg/relationship"),
    ("POST", "/ai_deployment/deployment"),
    ("POST", "/ai_inference/property"),
    ("POST", "/ai_inference/invoke"),
    ("DELETE", "/ws/workspace"),
}


def test_every_write_route_holds_its_workspace_lock(api):
    from fastapi.routing import APIRoute

    locked = {
        (method, route.path)
        for route in api.app.routes
        if isinstance(route, APIRoute)
        and getattr(route.endpoint, "one_write_per_workspace", False)
        for method in route.methods
    }
    assert locked == WRITE_ROUTES


@pytest.mark.parametrize("handed_over", [False, True])
def test_a_writer_that_stops_waiting_does_not_keep_the_lock(handed_over):
    """A request cancelled while it waits (the client went away), also
    when the lock was being handed to it, leaves the lock free."""
    from sindit.api.workspace_writes import WorkspaceWriteLock

    async def run():
        lock = WorkspaceWriteLock()
        await lock.acquire()
        waiter = asyncio.ensure_future(lock.acquire())
        await asyncio.sleep(0)
        if handed_over:
            lock.release()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        if not handed_over:
            lock.release()
        await asyncio.wait_for(lock.acquire(), timeout=1)

    asyncio.run(run())


def test_a_cancelled_writer_keeps_the_lock_until_its_route_has_ended():
    """A request cancelled while its route runs in a worker: the next write
    in the workspace starts only after that route has ended."""
    from sindit.api.workspace_writes import one_write_per_workspace

    entered, release = threading.Event(), threading.Event()
    order = []

    @one_write_per_workspace
    def slow(workspace):
        entered.set()
        release.wait(timeout=MEET_TIMEOUT)
        order.append("first ended")

    @one_write_per_workspace
    def next_write(workspace):
        order.append("second")

    async def run():
        workspace = types.SimpleNamespace(uri=EX + "cancelled-writer")
        first = asyncio.ensure_future(slow(workspace=workspace))
        assert await asyncio.to_thread(entered.wait, MEET_TIMEOUT)
        first.cancel()
        await asyncio.wait({first}, timeout=0.2)
        second = asyncio.ensure_future(next_write(workspace=workspace))
        await asyncio.sleep(0.2)
        assert order == []
        release.set()
        await asyncio.wait_for(second, timeout=MEET_TIMEOUT)
        await asyncio.gather(first, return_exceptions=True)

    asyncio.run(run())
    assert order == ["first ended", "second"]


# Node updates refresh running observers (B3.3, BE-18; AI nodes B6.6):
# ``POST /kg/node`` rebuilds the runtime of a connection, property or AI node
# whose settings it changes, in the caller's workspace.

NEW_TOPIC = "factory/line-2/temperature"


def _update(api, user, body):
    response = api.client.post("/kg/node", json=body, headers=_auth(api, user))
    assert response.status_code == 200, response.text
    assert response.json() == {"result": True}


def _deliver_on(connector, topic, payload):
    message = types.SimpleNamespace(
        topic=topic, payload=json.dumps(payload).encode("utf-8")
    )
    connector._on_message(connector.client, None, message)


@pytest.fixture
def streaming(fresh):
    """Alice and Bob each run an MQTT connection (accepted by the broker)
    with a streaming property on TOPIC, under the same URIs."""
    api = fresh
    for user in USERS:
        _post(api, user, "/kg/connection", _mqtt_connection(f"{user}.invalid"))
        _post(api, user, "/kg/streaming_property", _streaming_property(f"{user}'s"))
        _broker_answers(api.connectors.connections[_key(api, user, CONNECTION)].client)
    api.connector = api.connectors.connections[_key(api, "alice", CONNECTION)]
    api.prop = api.connectors.properties[_key(api, "alice", PROPERTY)]
    api.bob_prop = api.connectors.properties[_key(api, "bob", PROPERTY)]
    assert api.prop.topic == TOPIC and api.prop.connector is api.connector
    return api


def test_changing_the_mqtt_topic_with_a_node_update_takes_effect(streaming):
    """Alice changes her property's topic in the edit panel; values come from
    the new topic at once, not from the old one, without a restart of the
    connection. Bob's property with the same URI keeps its topic."""
    api = streaming

    _update(api, "alice", {"uri": PROPERTY, "streamingTopic": NEW_TOPIC})

    prop = api.connectors.properties[_key(api, "alice", PROPERTY)]
    assert prop is not api.prop and prop.topic == NEW_TOPIC
    assert prop.connector is api.connector
    assert api.connectors.connections[_key(api, "alice", CONNECTION)] is api.connector
    assert NEW_TOPIC in api.connector.client.subscribed
    _deliver_on(api.connector, NEW_TOPIC, {"temperature": 2})
    _deliver_on(api.connector, TOPIC, {"temperature": 1})
    assert str(_node(api, "alice", PROPERTY).propertyValue) == "2"
    assert api.connectors.properties[_key(api, "bob", PROPERTY)] is api.bob_prop
    assert api.bob_prop.topic == TOPIC


def test_changing_the_streaming_path_with_a_node_update_takes_effect(streaming):
    api = streaming

    _update(api, "alice", {"uri": PROPERTY, "streamingPath": "humidity"})

    _deliver_on(api.connector, TOPIC, {"temperature": 1, "humidity": 55})
    assert str(_node(api, "alice", PROPERTY).propertyValue) == "55"


def test_a_descriptive_node_update_keeps_the_running_runtimes(streaming):
    """Only the label, descriptions and the like change: nothing is
    rebuilt or restarted."""
    api = streaming

    _update(api, "alice", {"uri": PROPERTY, "label": "t", "propertyDescription": "d"})
    _update(api, "alice", {"uri": CONNECTION, "connectionDescription": "broker"})

    assert api.connectors.properties[_key(api, "alice", PROPERTY)] is api.prop
    assert api.connectors.connections[_key(api, "alice", CONNECTION)] is api.connector
    assert not api.connector.retired


def test_changing_the_broker_with_a_node_update_restarts_the_connection(streaming):
    """Alice moves her connection to another host; a connector for it
    replaces the running one and her property is attached to it. Bob's
    connection with the same URI keeps running."""
    api = streaming
    bob_connector = api.connectors.connections[_key(api, "bob", CONNECTION)]

    _update(api, "alice", {"uri": CONNECTION, "host": "moved.invalid"})

    new = api.connectors.connections[_key(api, "alice", CONNECTION)]
    assert new is not api.connector and new.host == "moved.invalid"
    assert api.connector.retired
    assert api.connectors.properties[_key(api, "alice", PROPERTY)].connector is new
    assert api.connectors.connections[_key(api, "bob", CONNECTION)] is bob_connector
    assert not bob_connector.retired and bob_connector.host == "bob.invalid"


def test_clearing_the_connection_with_a_node_update_detaches_the_property(streaming):
    api = streaming

    _update(api, "alice", {"uri": PROPERTY, "propertyConnection": None})

    assert _key(api, "alice", PROPERTY) not in api.connectors.properties
    assert PROPERTY not in api.connector._observers


MOVED_ENDPOINT = "http://moved.invalid/predict"
OTHER_DEPLOYMENT = EX + "other-deployment"


def _ai_runtimes(api, user):
    """The deployment invoker and the inference property invoker of
    ``user``'s workspace."""
    return (
        api.setup_ai.ai_model_invokers[_key(api, user, DEPLOYMENT)],
        api.setup_ai.ai_inference_properties[_key(api, user, PREDICTION)],
    )


def test_changing_the_endpoint_with_a_node_update_replaces_the_ai_invoker(ai):
    """B6.6: Alice moves her deployment to another endpoint in the edit
    panel; an invoker for it replaces the running one and her inference
    property is attached to it. Bob's deployment with the same URI keeps
    its invoker and property."""
    api = ai
    for user in USERS:
        assert _post_prediction(api, user).status_code == 200
    old, old_prop = _ai_runtimes(api, "alice")
    bob, bob_prop = _ai_runtimes(api, "bob")

    _update(api, "alice", {"uri": DEPLOYMENT, "endpointUrl": MOVED_ENDPOINT})

    new, prop = _ai_runtimes(api, "alice")
    assert new is not old and old.retired
    assert str(new.deployment_node.endpointUrl) == MOVED_ENDPOINT
    assert new.kg_connector.get_graph_uri() == api.workspaces["alice"]
    assert prop is not old_prop and old_prop.retired
    assert prop.connector is new and new._observers[PREDICTION] is prop
    assert _ai_runtimes(api, "bob") == (bob, bob_prop)
    assert not bob.retired and bob_prop.connector is bob


def test_clearing_the_endpoint_with_a_node_update_stops_the_ai_invoker(ai):
    """Without an endpoint the deployment has no invoker and is inactive;
    its property waits and is attached when an endpoint is set again."""
    api = ai
    assert _post_prediction(api, "alice").status_code == 200
    old, _ = _ai_runtimes(api, "alice")

    _update(api, "alice", {"uri": DEPLOYMENT, "endpointUrl": None})

    assert _key(api, "alice", DEPLOYMENT) not in api.setup_ai.ai_model_invokers
    assert _key(api, "alice", PREDICTION) not in api.setup_ai.ai_inference_properties
    assert old.retired
    assert _node(api, "alice", DEPLOYMENT).isActive is False

    _update(api, "alice", {"uri": DEPLOYMENT, "endpointUrl": MOVED_ENDPOINT})

    new, prop = _ai_runtimes(api, "alice")
    assert prop.connector is new


@pytest.mark.parametrize(
    "change, interval",
    [
        ({"updateInterval": 5}, 5),
        ({"inputMapping": {"temperature": EX + "temperature"}}, 60),
        ({"isEnabled": False}, 60),
    ],
)
def test_changing_an_inference_setting_with_a_node_update_rebuilds_its_invoker(
    ai, change, interval
):
    """B6.6: a new input mapping, interval or the like replaces the
    property's invoker on the same deployment invoker; the deployment's
    invoker keeps running."""
    api = ai
    assert _post_prediction(api, "alice").status_code == 200
    deployment, old = _ai_runtimes(api, "alice")

    _update(api, "alice", {"uri": PREDICTION, **change})

    assert _ai_runtimes(api, "alice")[0] is deployment and not deployment.retired
    prop = _ai_runtimes(api, "alice")[1]
    assert prop is not old and old.retired and old.connector is None
    assert prop.connector is deployment and deployment._observers[PREDICTION] is prop
    assert prop.update_interval == interval


def test_changing_the_deployment_of_a_property_with_a_node_update_moves_it(ai):
    api = ai
    _in_graph(api, "alice").save_node(
        AIModelDeployment(uri=OTHER_DEPLOYMENT, endpointUrl=MOVED_ENDPOINT)
    )
    assert _post_prediction(api, "alice").status_code == 200
    deployment, old = _ai_runtimes(api, "alice")

    _update(
        api,
        "alice",
        {"uri": PREDICTION, "inferenceDeployment": {"uri": OTHER_DEPLOYMENT}},
    )

    other = api.setup_ai.ai_model_invokers[_key(api, "alice", OTHER_DEPLOYMENT)]
    prop = api.setup_ai.ai_inference_properties[_key(api, "alice", PREDICTION)]
    assert prop.connector is other and other._observers[PREDICTION] is prop
    assert PREDICTION not in deployment._observers and old.retired


def test_a_retried_node_update_repairs_a_failed_rebuild(ai, monkeypatch):
    """The new endpoint is stored but its invoker could not be rebuilt
    (503); the same update sent again rebuilds it, though it changes no
    stored value. Once repaired, it rebuilds nothing again."""
    api = ai
    assert _post_prediction(api, "alice").status_code == 200
    old, _ = _ai_runtimes(api, "alice")
    real = api.kg_endpoints.update_deployment_invoker
    calls = []

    def fail_once(node, **kwargs):
        calls.append(str(node.endpointUrl))
        if len(calls) == 1:
            raise requests.exceptions.ConnectionError("unreachable")
        return real(node, **kwargs)

    monkeypatch.setattr(api.kg_endpoints, "update_deployment_invoker", fail_once)
    body = {"uri": DEPLOYMENT, "endpointUrl": MOVED_ENDPOINT}

    response = api.client.post("/kg/node", json=body, headers=_auth(api, "alice"))

    assert response.status_code == 503, response.text
    assert _ai_runtimes(api, "alice")[0] is old and not old.retired

    _update(api, "alice", body)

    new, prop = _ai_runtimes(api, "alice")
    assert new is not old and old.retired and prop.connector is new

    _update(api, "alice", body)

    assert calls == [MOVED_ENDPOINT, MOVED_ENDPOINT]
    assert _ai_runtimes(api, "alice")[0] is new


def test_a_deleted_node_owes_no_rebuild(ai, monkeypatch):
    """A rebuild that failed is dropped when the node is deleted, so a node
    created again under the URI is not rebuilt by an unchanged update."""
    api = ai
    key = _key(api, "alice", DEPLOYMENT)
    monkeypatch.setattr(api.kg_endpoints, "_unrefreshed", {key})

    response = api.client.delete(
        "/kg/node", params={"node_uri": DEPLOYMENT}, headers=_auth(api, "alice")
    )

    assert response.status_code == 200, response.text
    assert key not in api.kg_endpoints._unrefreshed


def test_a_refresh_listed_before_a_node_update_keeps_its_deployment(ai, monkeypatch):
    """``/ai_inference/refresh`` listed the property before a node update
    moved it to another deployment; the refresh reads it again and leaves
    it on the new deployment (round 1 finding 2 on !58)."""
    api = ai
    kg = _in_graph(api, "alice")
    kg.save_node(AIModelDeployment(uri=OTHER_DEPLOYMENT, endpointUrl=MOVED_ENDPOINT))
    assert _post_prediction(api, "alice").status_code == 200
    listed = kg.load_node_by_uri(PREDICTION)
    _update(
        api,
        "alice",
        {"uri": PREDICTION, "inferenceDeployment": {"uri": OTHER_DEPLOYMENT}},
    )
    real = api.setup_ai._iter_nodes_by_class

    def listed_before(class_uri, batch_size, kg_connector):
        if class_uri == str(AIInferenceProperty.CLASS_URI):
            return iter([listed])
        return real(class_uri, batch_size, kg_connector)

    monkeypatch.setattr(api.setup_ai, "_iter_nodes_by_class", listed_before)

    api.setup_ai.initialize_ai_inference(
        replace=True, username="alice", kg_connector=kg
    )

    prop = api.setup_ai.ai_inference_properties[_key(api, "alice", PREDICTION)]
    other = api.setup_ai.ai_model_invokers[_key(api, "alice", OTHER_DEPLOYMENT)]
    assert prop.connector is other and other._observers[PREDICTION] is prop
    deployment = api.setup_ai.ai_model_invokers[_key(api, "alice", DEPLOYMENT)]
    assert PREDICTION not in deployment._observers


def test_a_descriptive_node_update_keeps_the_ai_invokers(ai):
    """Only labels and descriptions change: no invoker is rebuilt."""
    api = ai
    assert _post_prediction(api, "alice").status_code == 200
    before = _ai_runtimes(api, "alice")

    _update(
        api, "alice", {"uri": DEPLOYMENT, "label": "m", "deploymentDescription": "d"}
    )
    _update(api, "alice", {"uri": PREDICTION, "label": "p", "propertyDescription": "d"})

    assert _ai_runtimes(api, "alice") == before
    assert not any(runtime.retired for runtime in before)


def test_an_unchanged_setting_sent_with_a_description_restarts_nothing(streaming):
    """The edit panel may send the whole node: only values that changed
    count, so an unchanged host and topic with a new description keep the
    connector and the property."""
    api = streaming

    _update(
        api,
        "alice",
        {"uri": CONNECTION, "host": "alice.invalid", "connectionDescription": "x"},
    )
    _update(
        api,
        "alice",
        {**_streaming_property("edited"), "propertyConnection": {"uri": CONNECTION}},
    )

    assert api.connectors.connections[_key(api, "alice", CONNECTION)] is api.connector
    assert not api.connector.retired
    assert api.connectors.properties[_key(api, "alice", PROPERTY)] is api.prop


@pytest.mark.parametrize("cleared", [None, ""])
def test_a_property_without_topic_waits_and_a_later_topic_restores_it(
    streaming, cleared
):
    """Clearing the topic (null or empty) leaves the property without a
    runtime and subscribes nothing; setting a topic again builds it, and
    its values arrive."""
    api = streaming

    _update(api, "alice", {"uri": PROPERTY, "streamingTopic": cleared})

    assert _key(api, "alice", PROPERTY) not in api.connectors.properties
    assert PROPERTY not in api.connector._observers
    assert api.connector.client.subscribed == []
    assert "None" not in api.connector.client.subscribed

    _update(api, "alice", {"uri": PROPERTY, "streamingTopic": NEW_TOPIC})

    prop = api.connectors.properties[_key(api, "alice", PROPERTY)]
    assert prop.topic == NEW_TOPIC and prop.connector is api.connector
    _deliver_on(api.connector, NEW_TOPIC, {"temperature": 3})
    assert str(_node(api, "alice", PROPERTY).propertyValue) == "3"


def test_a_changed_topic_is_unsubscribed_unless_another_property_uses_it(
    streaming,
):
    """The old filter is unsubscribed when no property of the connection
    uses it any more; while another property still does, it stays."""
    api = streaming
    other = {**_streaming_property("other"), "uri": EX + "other-temperature"}
    _post(api, "alice", "/kg/streaming_property", other)

    _update(api, "alice", {"uri": PROPERTY, "streamingTopic": NEW_TOPIC})

    assert TOPIC in api.connector.client.subscribed
    assert NEW_TOPIC in api.connector.client.subscribed

    _update(api, "alice", {"uri": other["uri"], "streamingTopic": NEW_TOPIC})

    assert TOPIC not in api.connector.client.subscribed


# Deleting a streaming property (GitLab issue #5, B7.5): ``DELETE /kg/node``
# detaches it, and its topic filter is unsubscribed unless another property
# of the connection still uses it.


def test_deleting_a_streaming_property_unsubscribes_its_topic(streaming, monkeypatch):
    """Alice deletes her only property on TOPIC: her connection unsubscribes
    it and keeps running. Bob's property with the same URI keeps its
    subscription."""
    api = streaming
    bob_connector = api.connectors.connections[_key(api, "bob", CONNECTION)]
    disconnects = []
    monkeypatch.setattr(
        api.connector.client, "disconnect", lambda: disconnects.append(True)
    )
    assert TOPIC in api.connector.client.subscribed

    _delete(api, "alice", PROPERTY)

    assert TOPIC not in api.connector.client.subscribed
    assert PROPERTY not in api.connector._observers
    assert _key(api, "alice", PROPERTY) not in api.connectors.properties
    assert api.connectors.connections[_key(api, "alice", CONNECTION)] is api.connector
    assert not api.connector.retired and disconnects == []
    assert TOPIC in bob_connector.client.subscribed
    assert bob_connector._observers[PROPERTY] is api.bob_prop


def test_deleting_a_streaming_property_keeps_a_topic_another_property_uses(
    streaming,
):
    """Another property of the connection on the same topic keeps the
    subscription and still gets values; the deleted one gets none."""
    api = streaming
    other = {**_streaming_property("other"), "uri": EX + "other-temperature"}
    _post(api, "alice", "/kg/streaming_property", other)

    _delete(api, "alice", PROPERTY)

    assert TOPIC in api.connector.client.subscribed
    assert list(api.connector._observers) == [other["uri"]]
    _deliver_on(api.connector, TOPIC, {"temperature": 5})
    assert str(_node(api, "alice", other["uri"]).propertyValue) == "5"
    assert _triples(api, "alice", PROPERTY) == set()
    assert api.prop.value is None


def test_a_message_after_the_delete_writes_nothing_for_the_property(streaming):
    """A message on the deleted property's topic that still arrives (sent
    before the unsubscription took effect) neither updates the detached
    property nor stores anything under its URI."""
    api = streaming

    _delete(api, "alice", PROPERTY)
    _deliver_on(api.connector, TOPIC, {"temperature": 7})

    assert api.prop.value is None and api.prop.connector is None
    assert _triples(api, "alice", PROPERTY) == set()
    assert not _in_workspace(api, "alice", PROPERTY)


def test_a_failed_subscription_leaves_no_observer():
    """A property whose subscription raises is not left attached, so a
    property with the same URI can be attached later."""
    from sindit.connectors.connector import Connector, Property

    class Failing(Property):
        uri = PROPERTY

        def attach(self, connector):
            raise ValueError("Invalid topic.")

        def update_value(self, connector, **kwargs):
            pass

    connector = Connector()
    with pytest.raises(ValueError):
        connector.attach(Failing())
    assert connector._observers == {}


# Create routes only create (X-01, B3.6, decision 3): path -> (stored class,
# body without a label).
CREATES = {
    "/kg/sindit_kg": (SINDITKG, {"uri": NEW}),
    "/kg/asset": (AbstractAsset, {"uri": NEW}),
    "/kg/connection": (
        Connection,
        {"uri": NEW, "type": "mqtt", "host": "new.invalid", "port": 1883},
    ),
    "/kg/asset_property": (AbstractAssetProperty, {"uri": NEW}),
    "/kg/database_property": (DatabaseProperty, {"uri": NEW}),
    "/kg/streaming_property": (StreamingProperty, {"uri": NEW}),
    "/kg/timeseries_property": (TimeseriesProperty, {"uri": NEW}),
    "/kg/file": (File, {"uri": NEW}),
    "/kg/s3_object": (S3ObjectProperty, {"uri": NEW}),
    "/kg/property_collection": (
        PropertyCollection,
        {"uri": NEW, "collectionProperties": []},
    ),
}


def _store_new(api, path, user="alice"):
    model, body = CREATES[path]
    _in_graph(api, user).save_node(model(**body, label="stored"))
    return {**body, "label": "sent"}


@pytest.mark.parametrize("path", CREATES)
def test_creating_a_stored_uri_is_refused_and_changes_nothing(fresh, path):
    """X-01: a create form named like a stored node replaced it (its
    properties gone, a success shown). Now 409; nothing stored or started."""
    api = fresh
    body = _store_new(api, path)
    before = _triples(api, "alice", NEW)

    response = api.client.post(path, json=body, headers=_auth(api, "alice"))

    assert response.status_code == 409, response.text
    assert NEW in response.json()["detail"]
    assert _triples(api, "alice", NEW) == before
    assert _key(api, "alice", NEW) not in api.connectors.connections
    assert _key(api, "alice", NEW) not in api.connectors.properties


@pytest.mark.parametrize("path", CREATES)
def test_a_create_with_overwrite_replaces_the_stored_node(fresh, path):
    api = fresh
    body = _store_new(api, path)

    response = api.client.post(
        path, params={"overwrite": "true"}, json=body, headers=_auth(api, "alice")
    )

    assert response.status_code == 200, response.text
    assert str(_node(api, "alice", NEW).label) == "sent"


def test_a_uri_stored_as_another_class_is_refused(fresh):
    api = fresh
    _store_new(api, "/kg/asset")

    response = api.client.post(
        "/kg/connection",
        json=CREATES["/kg/connection"][1],
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 409, response.text
    assert "another class" in response.json()["detail"]
    assert "overwrite" not in response.json()["detail"]
    assert isinstance(_node(api, "alice", NEW), AbstractAsset)


def test_untyped_data_under_the_uri_is_refused_and_kept(fresh):
    """Round 1, finding 1: data about the URI without a class (imported, for
    example) would be deleted by the save as well."""
    api = fresh
    graph = api.kg_service.dataset.graph(URIRef(api.workspaces["alice"]))
    graph.add((URIRef(NEW), RDFS.label, RDFLiteral("imported")))
    before = _triples(api, "alice", NEW)

    response = api.client.post(
        "/kg/asset", json={"uri": NEW, "label": "sent"}, headers=_auth(api, "alice")
    )

    assert response.status_code == 409, response.text
    assert "overwrite=true" in response.json()["detail"]
    assert _triples(api, "alice", NEW) == before


def test_a_uri_stored_only_in_another_workspace_can_be_created(fresh):
    api = fresh
    _store_new(api, "/kg/asset", user="bob")
    bob_before = _triples(api, "bob", NEW)

    _post(api, "alice", "/kg/asset", {"uri": NEW, "label": "alice's"})

    assert str(_node(api, "alice", NEW).label) == "alice's"
    assert _triples(api, "bob", NEW) == bob_before


def test_a_stored_node_sent_inside_a_create_is_refused(fresh):
    """A create also replaces the nodes sent in full inside it: one that is
    stored makes it a 409 too."""
    api = fresh
    _in_graph(api, "alice").save_node(
        AbstractAssetProperty(uri=PROPERTY, label="stored")
    )
    before = _triples(api, "alice", PROPERTY)

    response = api.client.post(
        "/kg/property_collection",
        json={
            "uri": NEW,
            "label": "collection",
            "collectionProperties": [{"uri": PROPERTY, "label": "sent"}],
        },
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 409, response.text
    assert PROPERTY in response.json()["detail"]
    assert _triples(api, "alice", PROPERTY) == before
    assert not _in_workspace(api, "alice", NEW)


def test_a_create_may_refer_to_stored_nodes(fresh):
    """References (``{"uri": ...}``) are not replaced, so they don't count."""
    api = fresh
    _in_graph(api, "alice").save_node(AbstractAsset(uri=NODE, label="stored"))
    before = _triples(api, "alice", NODE)

    _post(
        api,
        "alice",
        "/kg/sindit_kg",
        {"uri": NEW, "label": "kg", "assets": [{"uri": NODE}]},
    )

    assert _triples(api, "alice", NODE) == before
    assert _in_workspace(api, "alice", NEW)


def test_of_two_concurrent_creates_of_one_uri_only_one_succeeds(fresh):
    """The check and the write run under the workspace's write lock: the
    second create sees the first one's node. The first request's write is
    held until the second has been sent."""
    api = fresh
    held, release = threading.Event(), threading.Event()
    update = api.kg_service.graph_update
    released = []  # whether the first write was released, not timed out

    def first_waits(query):
        if not held.is_set():
            held.set()
            released.append(release.wait(timeout=MEET_TIMEOUT))
        return update(query)

    api.kg_service.graph_update = first_waits
    statuses = []

    def create(label):
        response = TestClient(api.app).post(
            "/kg/asset",
            json={"uri": NEW, "label": label},
            headers=_auth(api, "alice"),
        )
        statuses.append(response.status_code)

    from sindit.api.workspace_writes import workspace_write_lock

    lock = workspace_write_lock(api.workspaces["alice"])
    try:
        first = threading.Thread(target=create, args=("first",))
        first.start()
        assert held.wait(timeout=MEET_TIMEOUT)
        second = threading.Thread(target=create, args=("second",))
        second.start()
        # The second request waits for the lock (without it, it would have
        # checked and written by now).
        deadline = time.monotonic() + MEET_TIMEOUT
        while not lock._waiters:
            assert not statuses, "the second request did not wait for the lock"
            assert time.monotonic() < deadline
            time.sleep(0.01)
        release.set()
        first.join(timeout=MEET_TIMEOUT)
        second.join(timeout=MEET_TIMEOUT)
    finally:
        release.set()
        del api.kg_service.graph_update

    assert released == [True]
    assert sorted(statuses) == [200, 409]
    assert str(_node(api, "alice", NEW).label) == "first"


# Node update and delete details (B3.9).


def test_the_relationship_delete_refuses_other_nodes(seeded):
    """BE-34: ``DELETE /kg/relationship`` deleted any node it was given (with
    its references and relationships), without the connector and dataspace
    cleanup of ``DELETE /kg/node``. Now another class answers 422 and nothing
    is deleted."""
    api = seeded
    before = _triples(api, "alice", NODE)

    response = api.client.delete(
        "/kg/relationship",
        params={"relationship_uri": NODE},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 422, response.text
    assert _triples(api, "alice", NODE) == before
    assert _in_workspace(api, "alice", RELATIONSHIP)


def test_the_relationship_delete_answers_404_for_an_unknown_uri(seeded):
    api = seeded

    response = api.client.delete(
        "/kg/relationship",
        params={"relationship_uri": NEW},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 404, response.text


def test_a_relationship_is_deleted_with_the_references_to_it(seeded):
    api = seeded
    graph = api.kg_service.dataset.graph(URIRef(api.workspaces["alice"]))
    graph.add((URIRef(NODE), RDFS.seeAlso, URIRef(RELATIONSHIP)))
    # Round 1, finding 1: a node naming the relationship as a source lost all
    # its triples.
    graph.add((URIRef(NODE), GRAPH_MODEL.relationshipSource, URIRef(RELATIONSHIP)))
    node_before = _triples(api, "alice", NODE)

    response = api.client.delete(
        "/kg/relationship",
        params={"relationship_uri": RELATIONSHIP},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 200, response.text
    assert not _in_workspace(api, "alice", RELATIONSHIP)
    assert _triples(api, "alice", NODE) == node_before - {
        (URIRef(NODE), RDFS.seeAlso, URIRef(RELATIONSHIP)),
        (URIRef(NODE), GRAPH_MODEL.relationshipSource, URIRef(RELATIONSHIP)),
    }
    assert _in_workspace(api, "bob", RELATIONSHIP)


def test_the_relationship_delete_answers_422_for_an_invalid_uri(seeded):
    api = seeded

    response = api.client.delete(
        "/kg/relationship",
        params={"relationship_uri": "not a uri>"},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 422, response.text


def test_a_collection_without_properties_is_created(fresh):
    """BE-58: without ``collectionProperties`` the collection was saved and
    the answer was 500."""
    api = fresh

    response = api.client.post(
        "/kg/property_collection",
        json={"uri": NEW, "label": "empty"},
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 200, response.text
    assert isinstance(_node(api, "alice", NEW), PropertyCollection)


# Workspace sent with each request (X-06, decision 12): each browser tab can
# work in its own workspace, and a switch in one tab no longer retargets the
# others. Before, the header was ignored and every request used the current
# workspace.


def _home(api, user):
    """The name of ``user``'s current workspace (the one the fixture read)."""
    return api.workspaces[user].rsplit("/", 1)[1]


@pytest.fixture
def two_workspaces(fresh):
    """Alice has a second workspace, "Second", with a node at the same URI
    as her current workspace's; her current workspace stays the first."""
    api = fresh
    for name in ("Second", _home(api, "alice")):
        response = api.client.post(
            "/ws/switch", params={"workspace_name": name}, headers=_auth(api, "alice")
        )
        assert response.status_code == 200, response.text
        if name == "Second":
            api.second = response.json()["uri"].strip()
    _in_graph(api, "alice").save_node(AbstractAsset(uri=NODE, label="first node"))
    api.kg.for_graph(api.second).save_node(AbstractAsset(uri=NODE, label="second node"))
    return api


def _as(api, user, workspace=None):
    headers = _auth(api, user)
    if workspace is not None:
        headers["X-Workspace"] = workspace
    return headers


def _label(api, user, workspace=None):
    response = api.client.get(
        "/kg/node", params={"node_uri": NODE}, headers=_as(api, user, workspace)
    )
    assert response.status_code == 200, response.text
    return response.json()["label"]


def _current(api, user):
    response = api.client.get("/ws/get", headers=_auth(api, user))
    assert response.status_code == 200, response.text
    return response.json()["uri"].strip()


def test_requests_with_different_headers_read_their_own_workspaces(two_workspaces):
    api = two_workspaces

    assert _label(api, "alice", "Second") == "second node"
    assert _label(api, "alice", _home(api, "alice")) == "first node"
    # A workspace URI of the caller works as well as its name.
    assert _label(api, "alice", api.second) == "second node"
    # The header selects the workspace of one request only.
    assert _current(api, "alice") == api.workspaces["alice"]


def test_requests_with_different_headers_write_their_own_workspaces(
    two_workspaces,
):
    api = two_workspaces

    for workspace in ("Second", _home(api, "alice")):
        response = api.client.post(
            "/kg/node",
            json={"uri": NODE, "label": f"updated in {workspace}"},
            headers=_as(api, "alice", workspace),
        )
        assert response.status_code == 200, response.text
    response = api.client.post(
        "/kg/asset",
        json={"uri": NEW, "label": "new"},
        headers=_as(api, "alice", "Second"),
    )
    assert response.status_code == 200, response.text

    assert _label(api, "alice", "Second") == "updated in Second"
    assert _label(api, "alice") == f"updated in {_home(api, 'alice')}"
    graph = api.kg_service.dataset.graph(URIRef(api.second))
    assert (URIRef(NEW), None, None) in graph
    assert not _in_workspace(api, "alice", NEW)
    assert _current(api, "alice") == api.workspaces["alice"]


def test_a_write_takes_the_lock_of_the_workspace_its_header_names(two_workspaces):
    """While a write holds the lock of Alice's current workspace, a write to
    her other workspace goes ahead: the lock follows the header."""
    from sindit.api import workspace_writes

    api = two_workspaces
    lock = workspace_writes.workspace_write_lock(api.workspaces["alice"])
    asyncio.run(lock.acquire())
    with ThreadPoolExecutor(max_workers=1) as pool:
        write = pool.submit(
            api.client.post,
            "/kg/node",
            json={"uri": NODE, "label": "written meanwhile"},
            headers=_as(api, "alice", "Second"),
        )
        try:
            response = write.result(timeout=MEET_TIMEOUT)
        finally:
            lock.release()

    assert response.status_code == 200, response.text
    assert _label(api, "alice", "Second") == "written meanwhile"


def test_the_refresh_status_follows_the_header(two_workspaces):
    api = two_workspaces
    running = sys.modules["sindit.api.connection_endpoints"]._refreshes_running
    running.add(("alice", api.second))

    def status(workspace=None):
        response = api.client.get(
            "/connections/refresh/status", headers=_as(api, "alice", workspace)
        )
        assert response.status_code == 200, response.text
        return response.json()["status"]

    assert status("Second") == "running"
    assert status() == "idle"
    assert status(_home(api, "alice")) == "idle"


def test_an_answer_varies_on_the_workspace_header(two_workspaces):
    api = two_workspaces

    for workspace in (None, "Second"):
        response = api.client.get(
            "/kg/node", params={"node_uri": NODE}, headers=_as(api, "alice", workspace)
        )
        assert response.status_code == 200, response.text
        assert "x-workspace" in response.headers["vary"].lower()


@pytest.fixture
def registry(api):
    """Alice's stored workspaces, restored after the test."""
    service = sys.modules["sindit.initialize_authentication"].workspaceService
    saved = service.workspaces

    def add(name, uri):
        workspaces = dict(service.workspaces)
        workspaces["alice"] = {
            **workspaces["alice"],
            name: {"name": name, "uri": uri, "is_default": False},
        }
        service._save_workspaces(workspaces)

    yield add
    service._save_workspaces(saved)


def test_a_stored_uri_is_matched_before_a_name(two_workspaces, registry):
    """A workspace stored with a relative URI (``plant/Hall``), as GET
    /ws/list gives it, selects that workspace, not the workspace whose name
    the URI gives as a name (``plant-Hall``)."""
    api = two_workspaces
    registry("Hall", "plant/Hall")
    registry("plant-Hall", api.workspaces["alice"].rsplit("/", 1)[0] + "/plant-Hall")
    hall = api.kg.for_graph("plant/Hall")
    hall.save_node(AbstractAsset(uri=NODE, label="hall node"))
    api.kg.for_graph(
        api.workspaces["alice"].rsplit("/", 1)[0] + "/plant-Hall"
    ).save_node(AbstractAsset(uri=NODE, label="plant-hall node"))

    assert _label(api, "alice", "plant/Hall") == "hall node"
    assert _label(api, "alice", hall.get_graph_uri()) == "hall node"
    assert _label(api, "alice", "plant-Hall") == "plant-hall node"


def test_a_stored_uri_with_percent_escapes_is_matched_as_sent(two_workspaces, registry):
    """``GET /ws/list`` gives a stored URI as stored: one with an escape
    (``Line%2F1``) selects that workspace, not the one its decoded text
    names (``Line/1``)."""
    api = two_workspaces
    registry("Line-2F1", "plant/Line%2F1")
    registry("Line-1", "plant/Line/1")
    api.kg.for_graph("plant/Line%2F1").save_node(
        AbstractAsset(uri=NODE, label="escaped node")
    )
    api.kg.for_graph("plant/Line/1").save_node(
        AbstractAsset(uri=NODE, label="decoded node")
    )

    assert _label(api, "alice", "plant/Line%2F1") == "escaped node"
    assert _label(api, "alice", "plant/Line/1") == "decoded node"


def test_a_workspace_name_outside_latin_1_is_sent_percent_encoded(fresh, registry):
    """Browsers send only Latin-1 in headers: a name /ws/switch accepts with
    other characters is sent as percent-encoded UTF-8 (encodeURIComponent),
    in its name or URI form. The value is decoded before anything else, so
    it never selects the workspace its encoded text gives as a name."""
    api = fresh
    home = _home(api, "alice")
    name = "\u5de5\u5834"  # "factory" in Japanese
    response = api.client.post(
        "/ws/switch", params={"workspace_name": name}, headers=_auth(api, "alice")
    )
    assert response.status_code == 200, response.text
    uri = response.json()["uri"].strip()
    response = api.client.post(
        "/ws/switch", params={"workspace_name": home}, headers=_auth(api, "alice")
    )
    assert response.status_code == 200, response.text
    # The name /ws/switch gives the encoded text ("%" becomes "-").
    encoded_name = quote(name).replace("%", "-")
    encoded_uri = api.workspaces["alice"].rsplit("/", 1)[0] + "/" + encoded_name
    registry(encoded_name, encoded_uri)
    api.kg.for_graph(uri).save_node(AbstractAsset(uri=NODE, label="factory node"))
    api.kg.for_graph(encoded_uri).save_node(
        AbstractAsset(uri=NODE, label="encoded-name node")
    )
    _in_graph(api, "alice").save_node(AbstractAsset(uri=NODE, label="first node"))

    assert _label(api, "alice", quote(name)) == "factory node"
    assert _label(api, "alice", quote(uri, safe="")) == "factory node"
    assert _label(api, "alice", encoded_name) == "encoded-name node"
    assert _label(api, "alice") == "first node"
    # A value that is not percent-encoded UTF-8 names no workspace.
    response = api.client.get(
        "/kg/node", params={"node_uri": NODE}, headers=_as(api, "alice", "%FF")
    )
    assert response.status_code == 403, response.text


def test_ws_get_answers_the_workspace_of_the_header(two_workspaces):
    api = two_workspaces

    response = api.client.get("/ws/get", headers=_as(api, "alice", "Second"))

    assert response.status_code == 200, response.text
    assert response.json()["uri"].strip() == api.second
    assert response.json()["name"] == "Second"


@pytest.mark.parametrize(
    "workspace",
    [
        # Its local part is also the name of one of Alice's workspaces: a URI
        # is matched whole, never by its local part.
        "bobs URI",
        "bobs URI with a trailing slash",
        "NoSuchWorkspace",
        "",
        " ",
    ],
)
def test_a_header_naming_none_of_the_callers_workspaces_answers_403(
    two_workspaces, workspace
):
    """Another account's workspace and an unknown one get the same answer,
    so it does not tell whether another account has the workspace; nothing
    is read or written."""
    api = two_workspaces
    bobs = api.workspaces["bob"]
    workspace = {"bobs URI": bobs, "bobs URI with a trailing slash": bobs + "/"}.get(
        workspace, workspace
    )
    _in_graph(api, "bob").save_node(AbstractAsset(uri=NODE, label="bob's node"))
    answers = []

    for method, path, kwargs in (
        ("get", "/kg/node", {"params": {"node_uri": NODE}}),
        ("post", "/kg/asset", {"json": {"uri": NEW, "label": "x"}}),
        ("post", "/kg/node", {"json": {"uri": NODE, "label": "x"}}),
        ("delete", "/kg/node", {"params": {"node_uri": NODE}}),
        ("get", "/ws/get", {}),
    ):
        response = getattr(api.client, method)(
            path, headers=_as(api, "alice", workspace), **kwargs
        )
        assert response.status_code == 403, (path, response.text)
        answers.append(response.json())

    assert all(answer == answers[0] for answer in answers)
    assert "bob" not in json.dumps(answers[0])
    for user in USERS:
        assert not _in_workspace(api, user, NEW)
    assert _node(api, "bob", NODE).label == "bob's node"
    assert _node(api, "alice", NODE).label == "first node"
    assert _current(api, "alice") == api.workspaces["alice"]


def test_another_accounts_workspace_and_an_unknown_one_answer_alike(
    two_workspaces,
):
    api = two_workspaces
    bobs, unknown = api.workspaces["bob"], api.workspaces["bob"] + "-unknown"

    answers = [
        api.client.get("/kg/nodes", headers=_as(api, "alice", workspace))
        for workspace in (bobs, unknown)
    ]

    assert [a.status_code for a in answers] == [403, 403]
    assert answers[0].json() == answers[1].json()


def test_without_the_header_the_current_workspace_is_used_and_switch_sets_it(
    two_workspaces,
):
    api = two_workspaces
    assert _label(api, "alice") == "first node"

    response = api.client.post(
        "/ws/switch", params={"workspace_name": "Second"}, headers=_auth(api, "alice")
    )
    assert response.status_code == 200, response.text
    try:
        assert _label(api, "alice") == "second node"
        # A tab with its own workspace is not retargeted by the switch.
        assert _label(api, "alice", _home(api, "alice")) == "first node"
    finally:
        response = api.client.post(
            "/ws/switch",
            params={"workspace_name": _home(api, "alice")},
            headers=_auth(api, "alice"),
        )
        assert response.status_code == 200, response.text
