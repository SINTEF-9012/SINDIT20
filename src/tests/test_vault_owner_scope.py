"""Connection and AI deployment rebuilds read secrets from the owner's vault
only (BE-06).

Before this fix a rebuild without a username resolved the node's secret paths
in the global vault, which holds server secrets such as the token signing key,
and a path missing from the owner's vault started the connector without its
secret. Dataspace rebuilds are tested over HTTP in test_dataspace_endpoints.py.

The modules are imported against a stand-in ``sindit.initialize_kg_connectors``
(as in test_metamodel_auth.py), so no GraphDB is needed; the vaults are
temporary files. Connector and invoker classes are replaced by recorders, so
no external service is contacted.
"""

import importlib
import secrets
import sys
import threading
import types
from unittest import mock

import pytest

from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.connectors.connector_factory import connector_factory
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.knowledge_graph.graph_model import AbstractAssetProperty, Connection

GLOBAL_ONLY_PATH = "SECRET_KEY"
OWN_PATH = "connection/password"
EX = "http://example.org/test#"
GRAPH = "http://example.org/workspaces/alice"

_FRESH = (
    "sindit.initialize_kg_connectors",
    "sindit.initialize_vault",
    "sindit.connectors.setup_connectors",
    "sindit.ai_inference.setup_ai_inference",
)


class Recorder:
    """Stands in for a connector or invoker: records what it was built with
    and whether it was started (which would contact the external service)."""

    built: list = []
    started: list = []
    stopped: list = []

    def __init__(self, **kwargs):
        Recorder.built.append(kwargs)
        self.uri = kwargs.get("uri")
        self.is_connected = False
        self._observers = {}
        self.observers_lock = threading.Lock()

    def start(self, **_):
        Recorder.started.append(self.uri)

    def stop(self, **_):
        Recorder.stopped.append(self.uri)

    def cleanup(self):
        pass

    def check_destination(self):
        pass

    def attach(self, observer):
        self._observers[observer.uri] = observer
        observer.connector = self

    def detach(self, observer):
        # As Connector.detach: the property is cleaned up.
        observer.cleanup()
        self._observers.pop(observer.uri, None)


@pytest.fixture(scope="module")
def modules(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("vault_owner_scope")
    stand_in = types.ModuleType("sindit.initialize_kg_connectors")
    stand_in.sindit_kg_connector = mock.MagicMock()
    saved = {name: sys.modules.pop(name) for name in _FRESH if name in sys.modules}
    missing = object()
    saved_attrs = {}
    for name in _FRESH:
        parent, child = name.rsplit(".", 1)
        saved_attrs[name] = getattr(importlib.import_module(parent), child, missing)

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("USE_HASHICORP_VAULT", "False")
        mp.setenv("FSVAULT_PATH", str(tmp / "vault.properties"))
        sys.modules["sindit.initialize_kg_connectors"] = stand_in
        try:
            import sindit.ai_inference.setup_ai_inference as setup_ai
            import sindit.connectors.setup_connectors as setup_connectors
            import sindit.initialize_vault as vault

            mp.setattr(
                connector_factory, "create", lambda key, **kw: Recorder(key=key, **kw)
            )
            mp.setattr(setup_ai, "AIModelInvoker", Recorder)
            yield types.SimpleNamespace(
                vault=vault,
                connectors=setup_connectors,
                ai=setup_ai,
                kg=stand_in.sindit_kg_connector,
            )
        finally:
            for name in _FRESH:
                sys.modules.pop(name, None)
            sys.modules.update(saved)
            for name, value in saved_attrs.items():
                parent, child = name.rsplit(".", 1)
                if value is missing:
                    if hasattr(sys.modules[parent], child):
                        delattr(sys.modules[parent], child)
                else:
                    setattr(sys.modules[parent], child, value)


@pytest.fixture
def env(modules):
    """A server secret in the global vault only, and empty registries."""

    def reset():
        Recorder.built.clear()
        Recorder.started.clear()
        Recorder.stopped.clear()
        modules.kg.reset_mock(side_effect=True)
        modules.kg.get_graph_uri.return_value = GRAPH
        modules.connectors.connections.clear()
        modules.connectors.properties.clear()
        modules.connectors._orphaned_properties.clear()
        modules.ai.ai_model_invokers.clear()
        modules.ai.ai_inference_properties.clear()
        modules.ai._orphaned_properties.clear()

    reset()
    modules.server_secret = secrets.token_hex(16)
    modules.vault.secret_vault.storeSecret(GLOBAL_ONLY_PATH, modules.server_secret)
    assert (
        modules.vault.vault_service.get_vault("alice").resolveSecret(GLOBAL_ONLY_PATH)
        is None
    )
    yield modules
    modules.vault.secret_vault.deleteSecret(GLOBAL_ONLY_PATH)
    reset()


def _connection(**paths):
    return Connection(
        uri=EX + "connection",
        type="mqtt",
        host="broker.invalid",
        port=1883,
        username="service-user",
        **paths,
    )


def _deployment(api_key_path):
    return AIModelDeployment(
        uri=EX + "deployment",
        endpointUrl="http://model.invalid/predict",
        apiKeyPath=api_key_path,
    )


# ------------------------------------------------------------ connections


@pytest.mark.parametrize("field", ["passwordPath", "tokenPath"])
def test_connection_with_a_global_vault_path_is_not_started(env, field):
    node = _connection(**{field: GLOBAL_ONLY_PATH})

    result = env.connectors.update_connection_node(
        node, username="alice", kg_connector=env.kg
    )

    assert result is None
    assert Recorder.built == [] and Recorder.started == []
    assert (GRAPH, str(node.uri)) not in env.connectors.connections


@pytest.mark.parametrize("username", [None, "", "  "])
def test_connection_rebuild_without_username_raises(env, username):
    node = _connection(passwordPath=GLOBAL_ONLY_PATH)

    with pytest.raises(env.vault.VaultOwnerRequired):
        env.connectors.update_connection_node(
            node, username=username, kg_connector=env.kg
        )
    with pytest.raises(env.vault.VaultOwnerRequired):
        env.connectors.create_connector(node, username=username, kg_connector=env.kg)
    prop = AbstractAssetProperty(uri=EX + "property", propertyConnection=node)
    for async_start in (False, True):
        with pytest.raises(env.vault.VaultOwnerRequired):
            env.connectors.update_property_node(
                prop, async_start=async_start, username=username, kg_connector=env.kg
            )

    assert Recorder.built == [] and Recorder.started == []


def test_connection_uses_the_owners_secret(env):
    own = secrets.token_hex(16)
    alice = env.vault.vault_service.get_vault("alice")
    alice.storeSecret(OWN_PATH, own)
    try:
        env.connectors.update_connection_node(
            _connection(passwordPath=OWN_PATH), username="alice", kg_connector=env.kg
        )
    finally:
        alice.deleteSecret(OWN_PATH)

    (built,) = Recorder.built
    assert built["password"] == own and built["token"] is None
    assert Recorder.started == [EX + "connection"]


def test_connection_without_secret_paths_still_starts(env):
    env.connectors.update_connection_node(
        _connection(), username="alice", kg_connector=env.kg
    )

    (built,) = Recorder.built
    assert built["password"] is None and built["token"] is None
    assert Recorder.started == [EX + "connection"]


class PropertyDouble:
    """Stands in for an attached property; records ``cleanup`` (called when
    a property is detached)."""

    def __init__(self, uri):
        self.uri = uri
        self.connector = None
        self.cleaned = 0

    def attach(self, connector):
        pass

    def cleanup(self, *args, **kwargs):
        self.cleaned += 1


def _running_with_property(env):
    """Alice's connection runs with her secret and has a property; then the
    secret is deleted from her vault."""
    alice = env.vault.vault_service.get_vault("alice")
    alice.storeSecret(OWN_PATH, secrets.token_hex(16))
    node = _connection(passwordPath=OWN_PATH)
    old = env.connectors.update_connection_node(
        node, username="alice", kg_connector=env.kg
    )
    prop = PropertyDouble(EX + "property")
    old.attach(prop)
    env.connectors.properties[(GRAPH, prop.uri)] = prop
    alice.deleteSecret(OWN_PATH)
    return node, old, prop


def test_failed_connection_replacement_stops_the_old_one(env):
    """B2.2 (decision 21): the running connector does not go on with the
    secret it was built with; it is stopped and writes no status, and its
    property is cleaned up (never deleting stored data) and kept as an
    orphan until the connection is built again."""
    node, old, prop = _running_with_property(env)

    result = env.connectors.update_connection_node(
        node, username="alice", kg_connector=env.kg
    )

    assert result is None
    assert (GRAPH, str(node.uri)) not in env.connectors.connections
    assert Recorder.stopped[-1] == str(node.uri) and old.retired
    assert old._observers == {} and prop.connector is None
    assert prop.cleaned == 1
    assert (GRAPH, prop.uri) not in env.connectors.properties
    assert env.connectors._orphaned_properties == {(GRAPH, prop.uri): str(node.uri)}
    assert len(Recorder.built) == 1


def _refresh_nodes(env, monkeypatch, connection, prop_node):
    """Make the bulk refresh see ``connection`` and ``prop_node``."""

    def nodes(class_uri, batch_size, kg, stop=None):
        if class_uri == Connection.CLASS_URI:
            return iter([connection])
        return iter([prop_node])

    monkeypatch.setattr(env.connectors, "_iter_nodes_by_class", nodes)
    # Each node is read again when its update runs.
    stored = {str(connection.uri): connection, str(prop_node.uri): prop_node}
    env.kg.load_node_by_uri.side_effect = lambda uri, **kw: stored.get(str(uri))


def test_bulk_refresh_skips_properties_of_a_connection_not_rebuilt(env, monkeypatch):
    """The property pass of a refresh does not try to rebuild the property
    of a connection whose rebuild failed: it waits as an orphan of the
    torn-down connection."""
    node, old, prop = _running_with_property(env)
    prop_node = AbstractAssetProperty(
        uri=prop.uri, propertyConnection=URIRefNode(uri=str(node.uri))
    )
    _refresh_nodes(env, monkeypatch, node, prop_node)

    env.connectors.initialize_connections_and_properties(
        replace=True, username="alice", kg_connector=env.kg
    )

    assert (GRAPH, str(node.uri)) not in env.connectors.connections
    assert (GRAPH, prop.uri) not in env.connectors.properties
    assert env.connectors._orphaned_properties == {(GRAPH, prop.uri): str(node.uri)}
    assert prop.cleaned == 1
    assert len(Recorder.built) == 1


def test_bulk_refresh_still_refreshes_properties_of_rebuilt_connections(
    env, monkeypatch
):
    refreshed = []
    monkeypatch.setattr(
        env.connectors,
        "update_property_node",
        lambda node, **kw: refreshed.append(str(node.uri)),
    )
    node = _connection()
    prop_node = AbstractAssetProperty(
        uri=EX + "property", propertyConnection=URIRefNode(uri=str(node.uri))
    )
    _refresh_nodes(env, monkeypatch, node, prop_node)

    env.connectors.initialize_connections_and_properties(
        replace=True, username="alice", kg_connector=env.kg
    )

    assert refreshed == [EX + "property"]


def test_missing_secret_writes_only_the_status(env):
    """A connection not built for a missing secret is marked as not
    connected through the connector bound to its workspace; nothing else is
    written."""
    env.connectors.update_connection_node(
        _connection(passwordPath=GLOBAL_ONLY_PATH),
        username="alice",
        kg_connector=env.kg,
    )
    env.kg.set_connection_status.assert_called_once_with(EX + "connection", False)
    assert env.kg.save_node.call_count == 0


# --------------------------------------------------------- AI deployments


def test_deployment_with_a_global_vault_path_is_not_started(env):
    result = env.ai.update_deployment_invoker(
        _deployment(GLOBAL_ONLY_PATH), username="alice", kg_connector=env.kg
    )

    assert result is None
    assert Recorder.built == [] and Recorder.started == []
    assert env.ai.ai_model_invokers == {}


@pytest.mark.parametrize("username", [None, "", "  "])
def test_deployment_rebuild_without_username_raises(env, username):
    with pytest.raises(env.vault.VaultOwnerRequired):
        env.ai.update_deployment_invoker(
            _deployment(GLOBAL_ONLY_PATH), username=username, kg_connector=env.kg
        )
    with pytest.raises(env.vault.VaultOwnerRequired):
        env.ai.update_deployment_invoker(
            _deployment(GLOBAL_ONLY_PATH),
            async_start=True,
            username=username,
            kg_connector=env.kg,
        )

    assert Recorder.built == [] and Recorder.started == []


def test_deployment_uses_the_owners_key(env):
    own = secrets.token_hex(16)
    alice = env.vault.vault_service.get_vault("alice")
    alice.storeSecret(OWN_PATH, own)
    try:
        env.ai.update_deployment_invoker(
            _deployment(OWN_PATH), username="alice", kg_connector=env.kg
        )
    finally:
        alice.deleteSecret(OWN_PATH)

    (built,) = Recorder.built
    assert built["api_key"] == own
    assert Recorder.started == [EX + "deployment"]


def test_failed_deployment_replacement_stops_the_old_one(env):
    """B2.2 (decision 21): the running invoker does not go on with the key
    it was built with; it is stopped, the deployment is marked inactive in
    its workspace, and its property invoker is kept as an orphan."""
    alice = env.vault.vault_service.get_vault("alice")
    alice.storeSecret(OWN_PATH, secrets.token_hex(16))
    node = _deployment(OWN_PATH)
    old = env.ai.update_deployment_invoker(node, username="alice", kg_connector=env.kg)
    prop = PropertyDouble(EX + "inference")
    old.attach(prop)
    env.ai.ai_inference_properties[(GRAPH, prop.uri)] = prop
    alice.deleteSecret(OWN_PATH)

    result = env.ai.update_deployment_invoker(
        node, username="alice", kg_connector=env.kg
    )

    assert result is None
    assert env.ai.ai_model_invokers == {}
    assert env.ai.ai_inference_properties == {}
    assert env.ai._orphaned_properties == {(GRAPH, prop.uri): str(node.uri)}
    assert prop.connector is None
    assert Recorder.stopped == [str(node.uri)] and old.retired
    # Only isActive, in one update that writes nothing for a deleted node.
    ((uri, _, predicate, value), _) = env.kg.set_node_flag.call_args
    assert (uri, value) == (str(node.uri), False)
    assert str(predicate).endswith("isActive")
    assert env.kg.save_node.call_count == 0
    assert len(Recorder.built) == 1


# ------------------------------------------------------------------ vault


def test_resolve_user_secret_never_reads_the_global_vault(env):
    with pytest.raises(env.vault.UnresolvedSecret) as raised:
        env.vault.resolve_user_secret("alice", GLOBAL_ONLY_PATH)
    assert env.server_secret not in str(raised.value)
    with pytest.raises(env.vault.VaultOwnerRequired):
        env.vault.resolve_user_secret(None, GLOBAL_ONLY_PATH)
    assert env.vault.resolve_user_secret("alice", None) is None


def test_resolve_user_secret_fails_closed(env, monkeypatch):
    alice = env.vault.vault_service.get_vault("alice")
    # A whitespace path is a path, not "no path".
    with pytest.raises(env.vault.UnresolvedSecret):
        env.vault.resolve_user_secret("alice", "   ")
    # An empty stored value is no secret.
    alice.storeSecret(OWN_PATH, "")
    try:
        with pytest.raises(env.vault.UnresolvedSecret):
            env.vault.resolve_user_secret("alice", OWN_PATH)
    finally:
        alice.deleteSecret(OWN_PATH)

    def unreadable(username):
        raise PermissionError(f"/private/vault_{username}.properties")

    monkeypatch.setattr(env.vault.vault_service, "get_vault", unreadable)
    with pytest.raises(env.vault.UnresolvedSecret) as raised:
        env.vault.resolve_user_secret("alice", OWN_PATH)
    assert "/private" not in str(raised.value)
    # Without a path no vault is opened.
    assert env.vault.resolve_user_secret("alice", None) is None
    assert env.vault.resolve_user_secret("alice", "") is None
