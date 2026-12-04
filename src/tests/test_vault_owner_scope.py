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
import logging
import secrets
import sys
import threading
import types
from unittest import mock

import pytest

from sindit.connectors.connector_factory import connector_factory
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.knowledge_graph.graph_model import AbstractAssetProperty, Connection

GLOBAL_ONLY_PATH = "SECRET_KEY"
OWN_PATH = "connection/password"
EX = "http://example.org/test#"
WS_ALICE = "http://sindit.invalid/workspace#alice/default"
WS_BOB = "http://sindit.invalid/workspace#bob/default"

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

    def attach(self, observer):
        self._observers[observer.uri] = observer
        observer.connector = self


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
        modules.kg.reset_mock()
        modules.connectors.connections.clear()
        modules.connectors.properties.clear()
        modules.ai.ai_model_invokers.clear()
        modules.connectors._connection_workspaces.clear()
        modules.connectors._detached_properties.clear()
        modules.ai._invoker_workspaces.clear()
        modules.ai._detached_inference_properties.clear()
        modules.kg.get_graph_uri.return_value = WS_ALICE
        modules.ai.ai_inference_properties.clear()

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

    result = env.connectors.update_connection_node(node, username="alice")

    assert result is None
    assert Recorder.built == [] and Recorder.started == []
    assert str(node.uri) not in env.connectors.connections


@pytest.mark.parametrize("username", [None, "", "  "])
def test_connection_rebuild_without_username_raises(env, username):
    node = _connection(passwordPath=GLOBAL_ONLY_PATH)

    with pytest.raises(env.vault.VaultOwnerRequired):
        env.connectors.update_connection_node(node, username=username)
    with pytest.raises(env.vault.VaultOwnerRequired):
        env.connectors.create_connector(node, username=username)
    prop = AbstractAssetProperty(uri=EX + "property", propertyConnection=node)
    for async_start in (False, True):
        with pytest.raises(env.vault.VaultOwnerRequired):
            env.connectors.update_property_node(
                prop, async_start=async_start, username=username
            )

    assert Recorder.built == [] and Recorder.started == []


def test_connection_uses_the_owners_secret(env):
    own = secrets.token_hex(16)
    alice = env.vault.vault_service.get_vault("alice")
    alice.storeSecret(OWN_PATH, own)
    try:
        env.connectors.update_connection_node(
            _connection(passwordPath=OWN_PATH), username="alice"
        )
    finally:
        alice.deleteSecret(OWN_PATH)

    (built,) = Recorder.built
    assert built["password"] == own and built["token"] is None
    assert Recorder.started == [EX + "connection"]


def test_connection_without_secret_paths_still_starts(env):
    env.connectors.update_connection_node(_connection(), username="alice")

    (built,) = Recorder.built
    assert built["password"] is None and built["token"] is None
    assert Recorder.started == [EX + "connection"]


def _saved_with(env, field, workspace=WS_ALICE):
    """Values of ``field`` on the nodes saved to the knowledge graph, all
    through a connector bound to ``workspace``."""
    bound = env.kg.for_graph
    assert {c.args[0] for c in bound.call_args_list} <= {workspace}
    assert not env.kg.save_node.called
    return [getattr(c.args[0], field) for c in bound.return_value.save_node.mock_calls]


def _property(registry, uri):
    prop = types.SimpleNamespace(uri=uri, connector=None)
    registry[uri] = prop
    return prop


class DeferredPool:
    """Holds submitted background tasks until ``run`` is called."""

    def __init__(self):
        self.tasks = []

    def submit(self, fn):
        self.tasks.append(fn)

    def run(self):
        while self.tasks:
            self.tasks.pop(0)()


def test_failed_connection_replacement_stops_the_old_connector(env):
    alice = env.vault.vault_service.get_vault("alice")
    alice.storeSecret(OWN_PATH, secrets.token_hex(16))
    node = _connection(passwordPath=OWN_PATH)
    old = env.connectors.update_connection_node(node, username="alice")
    prop = _property(env.connectors.properties, EX + "property")
    old.attach(prop)
    alice.deleteSecret(OWN_PATH)

    result = env.connectors.update_connection_node(node, username="alice")

    assert result is None
    assert str(node.uri) not in env.connectors.connections
    assert Recorder.stopped[-1] == str(node.uri)
    assert prop.connector is None
    assert _saved_with(env, "isConnected")[-1] is False
    assert len(Recorder.built) == 1


def test_connection_gets_its_properties_back_when_the_secret_returns(env):
    alice = env.vault.vault_service.get_vault("alice")
    alice.storeSecret(OWN_PATH, secrets.token_hex(16))
    node = _connection(passwordPath=OWN_PATH)
    old = env.connectors.update_connection_node(node, username="alice")
    prop = _property(env.connectors.properties, EX + "property")
    old.attach(prop)
    alice.deleteSecret(OWN_PATH)
    env.connectors.update_connection_node(node, username="alice")

    alice.storeSecret(OWN_PATH, secrets.token_hex(16))
    try:
        new = env.connectors.update_connection_node(node, username="alice")
    finally:
        alice.deleteSecret(OWN_PATH)

    assert new is not None and new is not old
    assert env.connectors.connections[str(node.uri)] is new
    assert prop.connector is new
    assert new._observers == {prop.uri: prop}


def test_failed_replacement_leaves_another_workspaces_connection_running(env):
    bob = env.vault.vault_service.get_vault("bob")
    bob.storeSecret(OWN_PATH, secrets.token_hex(16))
    env.kg.get_graph_uri.return_value = WS_BOB
    try:
        bobs = env.connectors.update_connection_node(
            _connection(passwordPath=OWN_PATH), username="bob"
        )
    finally:
        bob.deleteSecret(OWN_PATH)
    prop = _property(env.connectors.properties, EX + "property")
    bobs.attach(prop)

    # Alice saves a connection with the same URI; her vault lacks the path.
    env.kg.get_graph_uri.return_value = WS_ALICE
    result = env.connectors.update_connection_node(
        _connection(passwordPath=OWN_PATH), username="alice"
    )

    assert result is None
    assert env.connectors.connections[EX + "connection"] is bobs
    assert Recorder.stopped == [EX + "connection"]  # only the stop before start
    assert prop.connector is bobs


def test_queued_start_of_a_retired_connection_does_not_run(env, monkeypatch):
    pool = DeferredPool()
    monkeypatch.setattr(env.connectors, "_connection_pool", pool)
    alice = env.vault.vault_service.get_vault("alice")
    alice.storeSecret(OWN_PATH, secrets.token_hex(16))
    node = _connection(passwordPath=OWN_PATH)
    env.connectors.update_connection_node(node, async_start=True, username="alice")
    assert len(pool.tasks) == 1 and Recorder.started == []
    alice.deleteSecret(OWN_PATH)
    env.connectors.update_connection_node(node, username="alice")

    pool.run()

    assert Recorder.started == []
    assert str(node.uri) not in env.connectors.connections


# --------------------------------------------------------- AI deployments


def test_deployment_with_a_global_vault_path_is_not_started(env):
    result = env.ai.update_deployment_invoker(
        _deployment(GLOBAL_ONLY_PATH), username="alice"
    )

    assert result is None
    assert Recorder.built == [] and Recorder.started == []
    assert env.ai.ai_model_invokers == {}


@pytest.mark.parametrize("username", [None, "", "  "])
def test_deployment_rebuild_without_username_raises(env, username):
    with pytest.raises(env.vault.VaultOwnerRequired):
        env.ai.update_deployment_invoker(
            _deployment(GLOBAL_ONLY_PATH), username=username
        )
    with pytest.raises(env.vault.VaultOwnerRequired):
        env.ai.update_deployment_invoker(
            _deployment(GLOBAL_ONLY_PATH), async_start=True, username=username
        )

    assert Recorder.built == [] and Recorder.started == []


def test_deployment_uses_the_owners_key(env):
    own = secrets.token_hex(16)
    alice = env.vault.vault_service.get_vault("alice")
    alice.storeSecret(OWN_PATH, own)
    try:
        env.ai.update_deployment_invoker(_deployment(OWN_PATH), username="alice")
    finally:
        alice.deleteSecret(OWN_PATH)

    (built,) = Recorder.built
    assert built["api_key"] == own
    assert Recorder.started == [EX + "deployment"]


def test_failed_deployment_replacement_stops_the_old_invoker(env):
    alice = env.vault.vault_service.get_vault("alice")
    alice.storeSecret(OWN_PATH, secrets.token_hex(16))
    node = _deployment(OWN_PATH)
    old = env.ai.update_deployment_invoker(node, username="alice")
    prop = _property(env.ai.ai_inference_properties, EX + "inference")
    old.attach(prop)
    alice.deleteSecret(OWN_PATH)

    result = env.ai.update_deployment_invoker(node, username="alice")

    assert result is None
    assert env.ai.ai_model_invokers == {}
    assert prop.connector is None
    assert Recorder.stopped[-1] == str(node.uri)
    assert _saved_with(env, "isActive")[-1] is False
    assert len(Recorder.built) == 1


def test_deployment_gets_its_properties_back_when_the_key_returns(env):
    alice = env.vault.vault_service.get_vault("alice")
    alice.storeSecret(OWN_PATH, secrets.token_hex(16))
    node = _deployment(OWN_PATH)
    old = env.ai.update_deployment_invoker(node, username="alice")
    prop = _property(env.ai.ai_inference_properties, EX + "inference")
    old.attach(prop)
    alice.deleteSecret(OWN_PATH)
    env.ai.update_deployment_invoker(node, username="alice")

    alice.storeSecret(OWN_PATH, secrets.token_hex(16))
    try:
        new = env.ai.update_deployment_invoker(node, username="alice")
    finally:
        alice.deleteSecret(OWN_PATH)

    assert env.ai.ai_model_invokers[str(node.uri)] is new
    assert prop.connector is new
    assert new._observers == {prop.uri: prop}


def test_failed_replacement_leaves_another_workspaces_invoker_running(env):
    bob = env.vault.vault_service.get_vault("bob")
    bob.storeSecret(OWN_PATH, secrets.token_hex(16))
    env.kg.get_graph_uri.return_value = WS_BOB
    try:
        bobs = env.ai.update_deployment_invoker(_deployment(OWN_PATH), username="bob")
    finally:
        bob.deleteSecret(OWN_PATH)

    env.kg.get_graph_uri.return_value = WS_ALICE
    result = env.ai.update_deployment_invoker(_deployment(OWN_PATH), username="alice")

    assert result is None
    assert env.ai.ai_model_invokers[EX + "deployment"] is bobs
    assert Recorder.stopped == []


def test_background_failure_saves_the_status_in_the_callers_workspace(env, monkeypatch):
    pool = DeferredPool()
    monkeypatch.setattr(env.ai, "_pool", pool)
    env.ai.update_deployment_invoker(
        _deployment(GLOBAL_ONLY_PATH), async_start=True, username="alice"
    )
    # Another request switches the shared graph before the task runs.
    env.kg.get_graph_uri.return_value = WS_BOB

    pool.run()

    assert _saved_with(env, "isActive", workspace=WS_ALICE) == [False]


def test_failed_status_save_is_logged(env, caplog):
    env.kg.for_graph.return_value.save_node.side_effect = RuntimeError("kg down")
    try:
        with caplog.at_level(logging.ERROR):
            env.ai.update_deployment_invoker(
                _deployment(GLOBAL_ONLY_PATH), username="alice"
            )
    finally:
        env.kg.for_graph.return_value.save_node.side_effect = None
    assert "could not save the status" in caplog.text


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
