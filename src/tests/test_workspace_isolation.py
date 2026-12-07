"""The workspace is carried explicitly, not read from the shared KG connector
(BE-01, decision 1 = (a); B2.0 spike, see "B2 design" in
docs/review-2026-12-fix-plan.md).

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
import importlib
import inspect
import json
import secrets
import sys
import threading
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from passlib.context import CryptContext
from rdflib import Dataset, URIRef

import sindit.connectors.connector_mqtt as connector_mqtt
import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.knowledge_graph.ai_inference_model import AIInferenceProperty
from sindit.knowledge_graph.graph_model import (
    AbstractAsset,
    Connection,
    DatabaseProperty,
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
        self.subscribed.append(topic)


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
        # Query files are read relative to the package directory.
        mp.chdir(Path(kg_connector_module.__file__).parents[1])
        mp.setenv("USE_KEYCLOAK", "False")
        mp.setenv("USE_HASHICORP_VAULT", "False")
        mp.setenv("SECRET_KEY", secrets.token_hex(32))
        mp.setenv("USER_PATH", str(tmp / "user.json"))
        mp.setenv("WORKSPACE_PATH", str(tmp / "workspace.json"))
        mp.setenv("FSVAULT_PATH", str(tmp / "vault.properties"))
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
def fresh(api):
    """An empty knowledge graph and no running connectors."""

    def reset():
        for connector in list(api.connectors.connections.values()):
            connector.stop(no_update_connection_status=True)
        api.connectors.connections.clear()
        api.connectors.properties.clear()
        api.kg_service.reset()
        FakeMQTTClient.unreachable = False

    reset()
    yield api
    reset()


def _auth(api, user):
    return {"Authorization": f"Bearer {api.tokens[user]}"}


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
    connector = api.connectors.connections[CONNECTION]
    assert api.connectors.properties[PROPERTY].connector is connector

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
        api.connectors.properties[PROPERTY],
        api.connectors.connections[CONNECTION],
    ):
        assert runtime.kg_connector is not api.kg
        assert runtime.kg_connector.get_graph_uri() == api.workspaces["alice"]


def test_a_failed_retry_keeps_both_workspaces_connections(elsewhere):
    """Bob's refresh meets Alice's disconnected connector registered under
    the same connection URI (the registry is keyed by URI until B2.2, BE-12)
    and restarts it. The failed restart marks Alice's connection, the one
    that tried, as not connected in her workspace; neither workspace's
    settings are copied into the other's."""
    api = elsewhere
    _post_alices_property(api)
    _in_graph(api, "bob").save_node(
        Connection(uri=CONNECTION, type="mqtt", host="bob.invalid", port=1884)
    )
    FakeMQTTClient.unreachable = True

    response = api.client.post("/connections/refresh", headers=_auth(api, "bob"))
    assert response.status_code == 200, response.text
    api.pool.drain()

    alice_connection = _node(api, "alice", CONNECTION)
    assert str(alice_connection.host) == "broker.invalid"
    assert int(alice_connection.port) == 1883
    assert alice_connection.isConnected is False
    bob_connection = _node(api, "bob", CONNECTION)
    assert str(bob_connection.host) == "bob.invalid"
    assert int(bob_connection.port) == 1884
    assert bob_connection.isConnected is None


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

    runtime = api.connectors.connections[CONNECTION]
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
        uri=CONNECTION, kg_connector=alice_kg, is_connected=True
    )
    api.connectors._mark_start_failed(runtime)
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

    api.connectors._mark_start_failed(runtime)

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
    assert CONNECTION not in api.connectors.connections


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
    assert CONNECTION not in api.connectors.connections


CONNECTION_TYPES = ("mqtt", "influxdb", "postgresql", "s3")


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
        json={
            "uri": CONNECTION,
            "type": kind,
            "host": "alice.invalid",
            "port": 1,
            "configuration": {"dbname": "d"},  # needed by PostgreSQL
        },
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200, response.text
    runtime = api.connectors.connections[CONNECTION]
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
    api.connectors.connections[CONNECTION] = RunningConnection()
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
    real = api.kg_endpoints.get_streaming_property

    async def first_chunk(**kwargs):
        # The route's generator loops until the client leaves; stop after
        # its first chunk.
        chunks = real(**kwargs)
        yield await chunks.__anext__()
        await chunks.aclose()

    monkeypatch.setattr(api.kg_endpoints, "get_streaming_property", first_chunk)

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
    deployment_invoker = api.setup_ai.ai_model_invokers[DEPLOYMENT]
    property_invoker = api.setup_ai.ai_inference_properties[PREDICTION]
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


def test_another_workspaces_running_ai_invokers_are_left_alone(ai):
    """Alice's invokers run; Bob saves and invokes nodes with the same URIs.
    The registries are keyed by URI until B2.2, so Bob finds Alice's
    invokers: they are not used for his invocation (no model call, nothing
    written in either workspace), not replaced and keep their observers."""
    api = ai
    assert _post_prediction(api, "alice").status_code == 200
    deployment_invoker = api.setup_ai.ai_model_invokers[DEPLOYMENT]
    property_invoker = api.setup_ai.ai_inference_properties[PREDICTION]
    response = api.client.post(
        "/ai_deployment/deployment",
        json=_deployment("bob", "http://bob-model.invalid/predict").model_dump(
            mode="json", exclude_none=True
        ),
        headers=_auth(api, "bob"),
    )
    assert response.status_code == 200, response.text
    assert _post_prediction(api, "bob").status_code == 200
    before = {user: _triples(api, user, PREDICTION) for user in USERS}
    response = api.client.post(
        "/ai_inference/invoke",
        params={"property_uri": PREDICTION},
        headers=_auth(api, "bob"),
    )

    assert response.status_code == 400, response.text
    assert api.model_calls == []
    assert {user: _triples(api, user, PREDICTION) for user in USERS} == before
    assert api.setup_ai.ai_model_invokers[DEPLOYMENT] is deployment_invoker
    assert api.setup_ai.ai_inference_properties[PREDICTION] is property_invoker
    assert property_invoker.connector is deployment_invoker
    assert deployment_invoker.thread is not None  # not stopped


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
    assert DEPLOYMENT not in api.setup_ai.ai_model_invokers
    assert len(pool.queued) == 1
    pool.drain()

    invoker = api.setup_ai.ai_model_invokers[DEPLOYMENT]
    assert invoker.kg_connector.get_graph_uri() == api.workspaces["alice"]
    assert _node(api, "alice", DEPLOYMENT).isActive is True
    assert _triples(api, "bob", DEPLOYMENT) == bob_before


def test_overlapping_ai_starts_of_the_same_uri_keep_the_first(ai, monkeypatch):
    """Alice and Bob start a deployment with the same URI at the same time:
    Bob's start begins while Alice's is between finding the slot empty and
    registering her invoker (her key lookup waits for his start, or for a
    moment if his start cannot get that far). Alice's invoker is the one
    registered and running; Bob's start gets none and stops nothing."""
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
    assert results["bob"] is None
    running = api.setup_ai.ai_model_invokers[DEPLOYMENT]
    assert running is results["alice"]
    assert running.kg_connector.get_graph_uri() == api.workspaces["alice"]
    assert running.thread is not None  # not stopped
