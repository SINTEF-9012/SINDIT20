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
created it. The other routes and workers still use the shared connector until
B2.1a/B2.1b.

The routes are tested over HTTP without GraphDB or an MQTT broker, as in
test_dataspace_endpoints.py: the API modules are imported against a stand-in
``sindit.initialize_kg_connectors`` whose ``SINDITKGConnector`` runs its SPARQL
on an in-memory rdflib dataset (named graphs kept apart, as in GraphDB); the
paho client is replaced by a fake, and a message is delivered by calling the
connector's ``on_message`` callback, as paho's network thread does.
"""

import importlib
import json
import secrets
import sys
import threading
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from passlib.context import CryptContext
from rdflib import Dataset

import sindit.connectors.connector_mqtt as connector_mqtt
import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.knowledge_graph.graph_model import AbstractAsset, StreamingProperty
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

PASSWORD = "only-for-this-test"
USERS = ("alice", "bob")
EX = "http://example.org/test#"
NODE = EX + "same-node"
CONNECTION = EX + "mqtt-connection"
PROPERTY = EX + "temperature"
TOPIC = "factory/line-1/temperature"
# Two requests that never meet within this time count as not concurrent.
MEET_TIMEOUT = 5

# Modules imported fresh here, and restored afterwards.
_FRESH = (
    "sindit.api.api",
    "sindit.api.authentication_endpoints",
    "sindit.api.kg_endpoints",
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
    records subscriptions."""

    def __init__(self, *args, **kwargs):
        self.subscribed = []

    def username_pw_set(self, username, password):
        pass

    def connect(self, host, port, keepalive):
        pass

    def loop_forever(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def subscribe(self, topic):
        self.subscribed.append(topic)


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
            import sindit.api.kg_endpoints  # noqa: F401 - node routes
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

    reset()
    yield api
    reset()


def _auth(api, user):
    return {"Authorization": f"Bearer {api.tokens[user]}"}


def _in_graph(api, user):
    """A connector that reads and writes ``user``'s workspace graph only."""
    return api.kg.for_graph(api.workspaces[user])


# GET /kg/node


def test_concurrent_reads_of_the_same_uri_each_get_their_own_workspace(
    fresh, monkeypatch
):
    """Alice and Bob read the same node URI at the same time. Bob's request
    selects his graph after Alice's request selected hers and before her
    query is sent (the shared connector's ``set_graph_uri`` waits for the
    other request's), and both queries are in flight together."""
    api = fresh
    for user in USERS:
        _in_graph(api, user).save_node(AbstractAsset(uri=NODE, label=f"{user}'s node"))

    both_selected = threading.Barrier(len(USERS), timeout=MEET_TIMEOUT)
    select_shared_graph = api.kg.set_graph_uri

    def selects_then_waits(uri):
        result = select_shared_graph(uri)
        both_selected.wait()
        return result

    monkeypatch.setattr(api.kg, "set_graph_uri", selects_then_waits)
    api.kg_service.meet = threading.Barrier(len(USERS), timeout=MEET_TIMEOUT)

    results, errors = {}, []

    def read(user):
        try:
            response = TestClient(api.app).get(
                "/kg/node", params={"node_uri": NODE}, headers=_auth(api, user)
            )
            results[user] = (response.status_code, response.json())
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
        assert body["label"] == f"{user}'s node", user


def test_get_node_reads_the_callers_graph_whatever_the_shared_graph(fresh, monkeypatch):
    """Alice's read does not depend on the shared connector's graph: here it
    stays on Bob's (as if her login no longer selected it, which is what
    B2.1 ends with)."""
    api = fresh
    for user in USERS:
        _in_graph(api, user).save_node(AbstractAsset(uri=NODE, label=f"{user}'s node"))
    api.kg.set_graph_uri(api.workspaces["bob"])
    monkeypatch.setattr(api.kg, "set_graph_uri", lambda uri: uri)

    response = api.client.get(
        "/kg/node", params={"node_uri": NODE}, headers=_auth(api, "alice")
    )

    assert response.status_code == 200, response.text
    assert response.json()["label"] == "alice's node"


def test_a_bound_connector_cannot_be_moved_to_another_graph(api):
    """A connector from ``for_graph`` belongs to one workspace for its whole
    life: a worker holding it cannot be switched by anyone."""
    bound = _in_graph(api, "alice")

    with pytest.raises(RuntimeError, match="bound"):
        bound.set_graph_uri(api.workspaces["bob"])

    assert bound.get_graph_uri() == api.workspaces["alice"]


# MQTT property writes


def _save_mqtt_connection(api, user):
    response = api.client.post(
        "/kg/connection",
        json={
            "uri": CONNECTION,
            "type": "mqtt",
            "host": "broker.invalid",
            "port": 1883,
        },
        headers=_auth(api, user),
    )
    assert response.status_code == 200, response.text


def _streaming_property(description):
    return {
        "uri": PROPERTY,
        "label": "temperature",
        "propertyDescription": description,
        "streamingTopic": TOPIC,
        "streamingPath": "temperature",
        "propertyConnection": {"uri": CONNECTION},
    }


def _deliver(connector, payload):
    """Deliver an MQTT message as paho's network thread does."""
    message = types.SimpleNamespace(
        topic=TOPIC, payload=json.dumps(payload).encode("utf-8")
    )
    connector._on_message(connector.client, None, message)


def _stored_value(api, user):
    node = _in_graph(api, user).load_node_by_uri(PROPERTY)
    assert isinstance(node, StreamingProperty), user
    return node.propertyValue


def test_an_mqtt_write_lands_in_the_workspace_the_property_belongs_to(fresh):
    """Alice's property keeps writing to Alice's workspace after Bob's
    request selected his; Bob's node with the same URI is left alone."""
    api = fresh
    _save_mqtt_connection(api, "alice")
    response = api.client.post(
        "/kg/streaming_property",
        json=_streaming_property("alice's"),
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200, response.text
    connector = api.connectors.connections[CONNECTION]
    assert api.connectors.properties[PROPERTY].connector is connector
    # Bob has a node with the same URI in his own workspace (not running).
    _in_graph(api, "bob").save_node(
        StreamingProperty(**_streaming_property("bob's"), propertyValue="untouched")
    )

    # Bob's request is the last one: it selects his graph on the shared
    # connector.
    me = api.client.get("/users/me/", headers=_auth(api, "bob"))
    assert me.status_code == 200, me.text
    assert api.kg.get_graph_uri() == api.workspaces["bob"]

    _deliver(connector, {"temperature": 21.5})

    assert str(_stored_value(api, "alice")) == "21.5"
    assert str(_stored_value(api, "bob")) == "untouched"


def test_the_property_keeps_the_graph_it_was_created_for(fresh):
    """The runtime property holds a connector bound to the creating request's
    workspace, not the shared connector."""
    api = fresh
    _save_mqtt_connection(api, "alice")
    response = api.client.post(
        "/kg/streaming_property",
        json=_streaming_property("alice's"),
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200, response.text

    prop = api.connectors.properties[PROPERTY]
    assert prop.kg_connector is not api.kg
    assert prop.kg_connector.get_graph_uri() == api.workspaces["alice"]
