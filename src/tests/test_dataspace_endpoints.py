"""Dataspace routes: server-side workspace, published-only callback (BE-04,
BE-05, BE-27).

Before this fix:
- ``POST /dataspace/management`` kept a client-chosen ``sinditWorkspaceUri``,
  so a user could bind their dataspace (and its callback) to another user's
  workspace graph;
- the callback ``GET /dataspace/node`` served any node of that workspace at a
  caller-chosen depth, published or not, and switched the shared graph;
- ``GET /dataspace/catalog`` returned the callback key (``authCode``);
- test, publish, sync and catalog rebuilt a missing connector without a
  username, so its key paths were resolved in the global vault, which holds
  server secrets such as the token signing key (BE-06).

The routes are tested over HTTP without GraphDB, as in test_metamodel_auth.py:
the API modules are imported against a stand-in
``sindit.initialize_kg_connectors`` whose ``SINDITKGConnector`` runs its SPARQL
on an in-memory rdflib dataset (named graphs included). The EDC Management API
is replaced by an in-memory fake. Authentication is the real in-memory service
with temporary user, workspace and vault files.
"""

import asyncio
import copy
import importlib
import json
import logging
import secrets
import sys
import threading
import time
import types

import pytest
from fastapi.testclient import TestClient
from passlib.context import CryptContext
from rdflib import Dataset, URIRef

import sindit.dataspace.connector_dataspace as connector_dataspace
import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.dataspace.edc_client import (
    EDCAssetOwnedElsewhere,
    EDCManagementClient,
    EDCManagementClientError,
)
from sindit.dataspace.edc_mapping import (
    asset_belongs_to,
    build_http_asset,
    contract_definition_id_for,
    edc_asset_id,
    legacy_edc_asset_id,
)
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.knowledge_graph.dataspace_model import DataspaceManagement
from sindit.knowledge_graph.ai_inference_model import AIInferenceProperty
from sindit.knowledge_graph.graph_model import (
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
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

PASSWORD = "only-for-this-test"
USERS = ("alice", "bob")
CALLBACK_KEY_PATH = "dataspace/callback-key"
EX = "http://example.org/test#"
PUBLISHED, UNPUBLISHED, CHILD = EX + "published", EX + "unpublished", EX + "child"

# Modules imported fresh here, and restored afterwards.
_FRESH = (
    "sindit.api.api",
    "sindit.api.authentication_endpoints",
    "sindit.api.dataspace_endpoints",
    "sindit.api.kg_endpoints",
    "sindit.api.workspace_endpoints",
    "sindit.connectors.setup_connectors",
    "sindit.dataspace.setup_dataspace",
    "sindit.initialize_authentication",
    "sindit.initialize_kg_connectors",
    "sindit.initialize_vault",
)


class InMemoryKGService:
    """Stands in for GraphDB: runs the connector's SPARQL on an rdflib
    dataset, so named graphs (workspaces) are kept apart as in GraphDB."""

    def __init__(self):
        self.reset()
        self.failure = None

    def reset(self):
        self.dataset = Dataset(default_union=True)

    def graph_query(self, query, accept):
        if self.failure:
            raise self.failure
        result = self.dataset.query(query)
        if result.type == "CONSTRUCT":
            return result.graph.serialize(format="turtle")
        return result.serialize(format="csv").decode()

    def graph_update(self, update):
        self.dataset.update(update)
        return types.SimpleNamespace(ok=True, content="")


class FakeEDC:
    """In-memory EDC Management API shared by every connector. ``keys`` has
    the management key of every client built, ``health_checks`` counts calls
    to the EDC's health endpoint, ``deleted_at`` has ``(endpoint, id)`` of
    every delete, ``contracts`` every contract definition by id, ``agreed``
    the ids of assets a contract agreement references."""

    agreed: set = set()
    assets: dict = {}
    contracts: dict = {}
    deleted: list = []
    deleted_at: list = []
    keys: list = []
    health_checks: list = []

    def __init__(self, endpoint=None, auth_type=None, auth_key=None, **_):
        self.endpoint = endpoint
        FakeEDC.keys.append(auth_key)

    def health_check(self):
        FakeEDC.health_checks.append(True)
        return True

    def create_policy_definition(self, payload):
        return payload["@id"]

    def list_assets(self, query=None):
        return [json.loads(json.dumps(a)) for a in FakeEDC.assets.values()]

    def get_asset(self, asset_id):
        asset = FakeEDC.assets.get(asset_id)
        return None if asset is None else json.loads(json.dumps(asset))

    def create_asset(self, payload, may_replace=None):
        existing = FakeEDC.assets.get(payload["@id"])
        if existing is not None and may_replace and not may_replace(existing):
            raise EDCAssetOwnedElsewhere(payload["@id"])
        FakeEDC.assets[payload["@id"]] = payload
        return payload["@id"]

    def create_contract_definition(self, payload):
        FakeEDC.contracts.setdefault(payload["@id"], payload)
        return payload["@id"]

    def delete_contract_definition(self, cd_id, strict=False):
        FakeEDC.deleted.append(cd_id)
        FakeEDC.deleted_at.append((self.endpoint, cd_id))
        return FakeEDC.contracts.pop(cd_id, None) is not None

    def delete_asset_unless_agreed(self, asset_id):
        if asset_id in FakeEDC.agreed:
            return "referenced"
        FakeEDC.deleted.append(asset_id)
        FakeEDC.deleted_at.append((self.endpoint, asset_id))
        return "deleted" if FakeEDC.assets.pop(asset_id, None) else "absent"


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("dataspace_endpoints")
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
        mp.setattr(connector_dataspace, "EDCManagementClient", FakeEDC)
        sys.modules["sindit.initialize_kg_connectors"] = stand_in
        try:
            from sindit.api.api import app
            import sindit.api.authentication_endpoints as auth_endpoints
            import sindit.api.dataspace_endpoints as ds_endpoints
            import sindit.api.kg_endpoints  # noqa: F401 - POST /kg/connection
            import sindit.api.workspace_endpoints  # noqa: F401 - POST /ws/switch
            import sindit.connectors.setup_connectors as setup_connectors
            import sindit.dataspace.setup_dataspace as setup_dataspace
            from sindit.initialize_authentication import workspaceService
            import sindit.initialize_vault as initialize_vault
            from sindit.initialize_vault import vault_service
            from sindit.authentication.models import User

            client = TestClient(app)
            tokens, workspaces, callback_keys = {}, {}, {}
            for user in USERS:
                response = client.post(
                    "/token", data={"username": user, "password": PASSWORD}
                )
                assert response.status_code == 200
                tokens[user] = response.json()["access_token"]
                workspace = workspaceService.get_current_workspace(User(username=user))
                workspaces[user] = str(workspace.uri).strip()
                callback_keys[user] = secrets.token_hex(16)
                vault_service.get_vault(user).storeSecret(
                    CALLBACK_KEY_PATH, callback_keys[user]
                )

            yield types.SimpleNamespace(
                app=app,
                auth_endpoints=auth_endpoints,
                ds_endpoints=ds_endpoints,
                setup_dataspace=setup_dataspace,
                setup_connectors=setup_connectors,
                client=client,
                kg=stand_in.sindit_kg_connector,
                kg_service=stand_in.sindit_kg_connector._SINDITKGConnector__kg_service,
                registry=setup_dataspace.dataspace_connectors,
                loaded=setup_dataspace._initialized_workspaces,
                tokens=tokens,
                workspaces=workspaces,
                callback_keys=callback_keys,
                vault=initialize_vault,
                workspace_service=workspaceService,
                user_vault=vault_service.get_vault,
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
    """Each test starts with an empty knowledge graph, no running connectors
    and an empty EDC."""

    def reset():
        api.kg_service.reset()
        api.kg_service.failure = None
        api.ds_endpoints._startup.stop.set()
        api.registry.clear()
        api.loaded.clear()
        api.setup_dataspace._incomplete.clear()
        api.setup_dataspace._lazy_retry_at.clear()
        api.setup_dataspace._unlisted_workspaces.clear()
        api.setup_dataspace._not_started.clear()
        FakeEDC.assets.clear()
        FakeEDC.contracts.clear()
        FakeEDC.agreed.clear()
        FakeEDC.deleted.clear()
        FakeEDC.deleted_at.clear()
        FakeEDC.keys.clear()
        FakeEDC.health_checks.clear()
        api.app.dependency_overrides.clear()

    reset()
    yield api
    reset()


def _auth(api, user):
    return {"Authorization": f"Bearer {api.tokens[user]}"}


def _in_graph(api, graph_uri):
    return api.kg.for_graph(graph_uri)


def _dataspace_body(uri, **extra):
    return {
        "uri": uri,
        "endpoint": "http://edc.invalid/management",
        "authenticationType": "tokenbased",
        "sinditApiBaseUrl": "http://sindit.invalid:9017",
        "sinditCallbackKeyPath": CALLBACK_KEY_PATH,
        **extra,
    }


def _create_dataspace(api, user, uri, overwrite=False, **extra):
    response = api.client.post(
        "/dataspace/management",
        params={"overwrite": "true"} if overwrite else {},
        json=_dataspace_body(uri, **extra),
        headers=_auth(api, user),
    )
    assert response.status_code == 200, response.text
    return response


def _save_alice_nodes(api):
    kg = _in_graph(api, api.workspaces["alice"])
    child = AbstractAssetProperty(uri=CHILD, label="child-only-at-depth-2")
    kg.save_node(child)
    kg.save_node(
        AbstractAsset(
            uri=PUBLISHED, label="published", assetProperties=[URIRefNode(uri=CHILD)]
        )
    )
    kg.save_node(AbstractAsset(uri=UNPUBLISHED, label="not-for-consumers"))


def _publish(api, user, dataspace_uri, node_uris):
    response = api.client.post(
        "/dataspace/publish",
        params={"uri": dataspace_uri},
        json={"node_uris": node_uris},
        headers=_auth(api, user),
    )
    assert response.status_code == 200, response.text


def _callback(api, dataspace_uri, node_uri, key, **params):
    return api.client.get(
        "/dataspace/node",
        params={
            "dataspace_uri": dataspace_uri,
            "workspace_uri": api.workspaces["alice"],
            "node_uri": node_uri,
            **params,
        },
        headers={"X-Api-Key": key},
    )


@pytest.fixture
def published(fresh):
    """Alice's dataspace with PUBLISHED published and UNPUBLISHED not."""
    api = fresh
    dataspace_uri = EX + "alice-dataspace"
    _save_alice_nodes(api)
    _create_dataspace(api, "alice", dataspace_uri)
    _publish(api, "alice", dataspace_uri, [PUBLISHED])
    api.dataspace_uri = dataspace_uri
    return api


# ------------------------------------------------------------------- BE-04


def _assert_bound_to_alice(api, dataspace_uri):
    """The dataspace's only running connector is keyed by and reads Alice's
    workspace."""
    running = {
        key: connector
        for key, connector in api.registry.items()
        if key.endswith(f"::{dataspace_uri}")
    }
    assert list(running) == [f"{api.workspaces['alice']}::{dataspace_uri}"]
    connector = next(iter(running.values()))
    assert connector.sindit_workspace_uri == api.workspaces["alice"]


def test_management_ignores_client_workspace_uri(fresh):
    api = fresh
    dataspace_uri = EX + "forged"
    _create_dataspace(
        api, "alice", dataspace_uri, sinditWorkspaceUri=api.workspaces["bob"]
    )

    stored = _in_graph(api, api.workspaces["alice"]).get_dataspace_node_by_uri(
        dataspace_uri
    )
    assert str(stored.sinditWorkspaceUri) == api.workspaces["alice"]
    _assert_bound_to_alice(api, dataspace_uri)


def test_stored_foreign_workspace_uri_is_not_used(fresh):
    """A node saved before this fix with another user's workspace binds the
    workspace it is stored in when its connector is rebuilt."""
    api = fresh
    dataspace_uri = EX + "stored-forged"
    _in_graph(api, api.workspaces["alice"]).save_node(
        DataspaceManagement(
            **_dataspace_body(dataspace_uri, sinditWorkspaceUri=api.workspaces["bob"])
        )
    )

    response = api.client.get("/dataspace", headers=_auth(api, "alice"))
    assert response.status_code == 200
    _assert_bound_to_alice(api, dataspace_uri)


def _assert_root_has_no_graph(api):
    """The shared root connector has no workspace graph: no request selected
    one on it (BE-01, decision 26)."""
    with pytest.raises(kg_connector_module.NoWorkspaceGraph):
        api.kg.get_graph_uri()


def test_management_writes_only_the_callers_graph(fresh):
    api = fresh
    dataspace_uri = EX + "same-uri"
    bob_kg = _in_graph(api, api.workspaces["bob"])
    bob_kg.save_node(
        DataspaceManagement(
            **_dataspace_body(dataspace_uri, dataspaceDescription="bob's")
        )
    )
    _create_dataspace(api, "alice", dataspace_uri, dataspaceDescription="alice's")

    bob_node = bob_kg.get_dataspace_node_by_uri(dataspace_uri)
    assert str(bob_node.dataspaceDescription) == "bob's"
    alice_node = _in_graph(api, api.workspaces["alice"]).get_dataspace_node_by_uri(
        dataspace_uri
    )
    assert str(alice_node.dataspaceDescription) == "alice's"
    _assert_bound_to_alice(api, dataspace_uri)
    _assert_root_has_no_graph(api)


def test_loading_reads_only_the_given_workspace(fresh):
    api = fresh
    for user in USERS:
        _in_graph(api, api.workspaces[user]).save_node(
            DataspaceManagement(**_dataspace_body(EX + f"{user}-dataspace"))
        )

    api.setup_dataspace.load_dataspaces_for_current_graph(
        force=True,
        username="alice",
        kg_connector=_in_graph(api, api.workspaces["alice"]),
    )

    assert list(api.registry) == [f"{api.workspaces['alice']}::{EX}alice-dataspace"]
    connector = api.registry[f"{api.workspaces['alice']}::{EX}alice-dataspace"]
    # Its sync and status writes go to Alice's graph too.
    assert connector.kg_connector.get_graph_uri() == api.workspaces["alice"]


def test_a_dataspace_route_reads_the_callers_workspace_once(fresh, monkeypatch):
    """The dataspace routes use the login dependency's workspace (BE-01,
    B2.1a) instead of reading the registry a second time."""
    api = fresh
    service = api.workspace_service
    calls = []
    real = service.get_current_workspace

    def counted(user):
        calls.append(user.username)
        return real(user)

    monkeypatch.setattr(service, "get_current_workspace", counted)

    response = api.client.get("/dataspace", headers=_auth(api, "alice"))

    assert response.status_code == 200, response.text
    assert calls == ["alice"]


def test_switch_loads_the_dataspaces_of_the_new_workspace(fresh):
    """``POST /ws/switch`` starts the dataspaces stored in the workspace it
    switches to, read from that workspace's graph, and selects no graph on
    the shared connector (BE-01, B2.1a): later requests read the new
    workspace from the registry."""
    api = fresh
    base, current_name = api.workspaces["alice"].rsplit("/", 1)
    second = f"{base}/second"
    dataspace_uri = EX + "second-dataspace"
    _in_graph(api, second).save_node(
        DataspaceManagement(**_dataspace_body(dataspace_uri))
    )
    try:
        response = api.client.post(
            "/ws/switch",
            params={"workspace_name": "second"},
            headers=_auth(api, "alice"),
        )

        assert response.status_code == 200, response.text
        assert response.json()["uri"] == second
        connector = api.registry[f"{second}::{dataspace_uri}"]
        assert connector.kg_connector.get_graph_uri() == second
        _assert_root_has_no_graph(api)
    finally:
        response = api.client.post(
            "/ws/switch",
            params={"workspace_name": current_name},
            headers=_auth(api, "alice"),
        )
        assert response.status_code == 200, response.text
        assert response.json()["uri"] == api.workspaces["alice"]


# ------------------------------------------------------------------- BE-05


def test_callback_serves_a_published_node(published):
    api = published
    response = _callback(api, api.dataspace_uri, PUBLISHED, api.callback_keys["alice"])
    assert response.status_code == 200, response.text
    assert response.json()["uri"] == PUBLISHED


def test_callback_reads_through_the_dataspace_connectors_own_kg(published, monkeypatch):
    """The callback reads the published list and the node through the
    dataspace connector's own bound KG connector, the one its sync and status
    writes use (B2.1a); here that connector reads Bob's graph, where the
    dataspace is not stored."""
    api = published
    connector = api.registry[f"{api.workspaces['alice']}::{api.dataspace_uri}"]
    monkeypatch.setattr(
        connector, "kg_connector", _in_graph(api, api.workspaces["bob"])
    )

    response = _callback(api, api.dataspace_uri, PUBLISHED, api.callback_keys["alice"])

    assert response.status_code == 404, response.text


def test_callback_rejects_an_unpublished_node(published):
    api = published
    response = _callback(
        api, api.dataspace_uri, UNPUBLISHED, api.callback_keys["alice"]
    )
    assert response.status_code == 404
    assert "not-for-consumers" not in response.text


def test_callback_rejects_a_node_after_unpublish(published):
    api = published
    response = api.client.request(
        "DELETE",
        "/dataspace/publish",
        params={"uri": api.dataspace_uri},
        json={"node_uris": [PUBLISHED]},
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200
    response = _callback(api, api.dataspace_uri, PUBLISHED, api.callback_keys["alice"])
    assert response.status_code == 404


def test_callback_ignores_a_depth_parameter(published):
    api = published
    key = api.callback_keys["alice"]
    default = _callback(api, api.dataspace_uri, PUBLISHED, key)
    deep = _callback(api, api.dataspace_uri, PUBLISHED, key, depth=5)
    assert default.status_code == deep.status_code == 200
    assert deep.json() == default.json()
    assert "child-only-at-depth-2" not in deep.text


def test_callback_rejects_a_listed_node_that_no_longer_exists(published):
    api = published
    # Only the node's own triples: the published list still names it.
    graph = api.workspaces["alice"]
    api.kg_service.dataset.update(
        f"DELETE WHERE {{ GRAPH <{graph}> {{ <{PUBLISHED}> ?p ?o }} }}"
    )
    response = _callback(api, api.dataspace_uri, PUBLISHED, api.callback_keys["alice"])
    assert response.status_code == 404


def test_callback_reports_a_failed_kg_query_without_detail(published):
    api = published
    api.kg_service.failure = RuntimeError("internal graphdb detail")
    response = _callback(api, api.dataspace_uri, PUBLISHED, api.callback_keys["alice"])
    assert response.status_code == 503
    assert "internal graphdb detail" not in response.text


def test_callback_still_requires_the_key(published):
    api = published
    response = _callback(api, api.dataspace_uri, PUBLISHED, "wrong-key")
    assert response.status_code == 401


def test_callback_neither_uses_nor_changes_the_shared_graph(published):
    """The callback has no user; it reads the dataspace's own workspace and
    selects no graph on the shared root connector."""
    api = published
    response = _callback(api, api.dataspace_uri, PUBLISHED, api.callback_keys["alice"])
    assert response.status_code == 200, response.text
    _assert_root_has_no_graph(api)


def test_a_dataspace_connector_writes_its_status_to_its_workspace_after_a_switch(
    published,
):
    """Alice's running dataspace connector writes its status to her workspace
    after Bob, who has a dataspace with the same URI, switched workspace
    (BE-01, B2.1b)."""
    api = published
    bob_kg = _in_graph(api, api.workspaces["bob"])
    bob_kg.save_node(
        DataspaceManagement(
            **_dataspace_body(
                api.dataspace_uri, dataspaceDescription="bob's", isActive=True
            )
        )
    )
    connector = api.registry[f"{api.workspaces['alice']}::{api.dataspace_uri}"]
    home = api.workspaces["bob"].rsplit("/", 1)[1]
    response = api.client.post(
        "/ws/switch", params={"workspace_name": "elsewhere"}, headers=_auth(api, "bob")
    )
    try:
        assert response.status_code == 200, response.text
        connector.update_connection_status(False)

        # Checked before Bob switches back, which reloads his dataspaces.
        alice_kg = _in_graph(api, api.workspaces["alice"])
        alice_node = alice_kg.get_dataspace_node_by_uri(api.dataspace_uri)
        assert alice_node.isActive is False
        bob_node = bob_kg.get_dataspace_node_by_uri(api.dataspace_uri)
        assert bob_node.isActive is True
        assert str(bob_node.dataspaceDescription) == "bob's"
    finally:
        response = api.client.post(
            "/ws/switch", params={"workspace_name": home}, headers=_auth(api, "bob")
        )
        assert response.status_code == 200, response.text


# ------------------------------------------------------------------- BE-27


def test_catalog_contains_no_callback_key(published):
    api = published
    response = api.client.get(
        "/dataspace/catalog",
        params={"uri": api.dataspace_uri},
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert api.callback_keys["alice"] not in response.text
    data_address = body[0]["dataAddress"]
    assert "authCode" not in data_address and "authKey" not in data_address
    # The EDC itself keeps the key: the data plane needs it.
    assert any(
        a["dataAddress"].get("authCode") == api.callback_keys["alice"]
        for a in FakeEDC.assets.values()
    )


def test_catalog_hides_prefixed_and_expanded_credential_fields(published):
    api = published
    key = api.callback_keys["alice"]
    (asset,) = FakeEDC.assets.values()
    data_address = asset["dataAddress"]
    data_address["edc:authCode"] = key
    data_address["https://w3id.org/edc/v0.0.1/ns/authCode"] = key
    data_address["edc:secretName"] = key
    response = api.client.get(
        "/dataspace/catalog",
        params={"uri": api.dataspace_uri},
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200
    assert key not in response.text
    (returned,) = response.json()
    assert returned["dataAddress"]["baseUrl"] == data_address["baseUrl"]


def test_edc_errors_neither_raise_nor_log_body_or_reason(caplog):
    key = secrets.token_hex(16)
    client = EDCManagementClient(endpoint="http://edc.invalid/management")
    echoed = types.SimpleNamespace(
        status_code=500,
        reason=f"Proxy error: authCode={key}",
        text=json.dumps({"dataAddress": {"authCode": key}}),
    )
    client._client = types.SimpleNamespace(post=lambda *a, **k: echoed)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(EDCManagementClientError) as raised:
            client.list_assets()

    assert "500" in str(raised.value)
    assert key not in str(raised.value)
    assert key not in caplog.text


# ------------------------------------------------------------------- BE-06

# A path that exists only in the global vault: the in-memory auth service
# keeps its signing key there under this name.
GLOBAL_ONLY_PATH = "SECRET_KEY"
MANAGEMENT_KEY_PATH = "dataspace/management-key"

# The routes that rebuild a dataspace's connector when it is not running.
REBUILDING_ROUTES = [
    ("POST", "/dataspace/test_connection", None, 200),
    ("POST", "/dataspace/publish", {"node_uris": [PUBLISHED]}, 200),
    ("POST", "/dataspace/sync", None, 400),
    ("GET", "/dataspace/catalog", None, 400),
]


def _not_running_dataspace(api, key_path):
    """Alice's dataspace with its management key at ``key_path``, stored but
    not running although her workspace counts as loaded (as after a start
    that failed), so the next route rebuilds its connector."""
    dataspace_uri = EX + "not-running"
    _in_graph(api, api.workspaces["alice"]).save_node(
        DataspaceManagement(
            **_dataspace_body(
                dataspace_uri,
                authenticationKeyPath=key_path,
                sinditWorkspaceUri=api.workspaces["alice"],
            )
        )
    )
    api.loaded.add(api.workspaces["alice"])
    return dataspace_uri


@pytest.fixture
def server_secret(fresh):
    """A server secret in the global vault only."""
    value = secrets.token_hex(16)
    fresh.vault.secret_vault.storeSecret(GLOBAL_ONLY_PATH, value)
    assert fresh.user_vault("alice").resolveSecret(GLOBAL_ONLY_PATH) is None
    yield value
    fresh.vault.secret_vault.deleteSecret(GLOBAL_ONLY_PATH)


@pytest.mark.parametrize(
    "method,path,body,status", REBUILDING_ROUTES, ids=[r[1] for r in REBUILDING_ROUTES]
)
def test_rebuild_does_not_resolve_a_global_vault_path(
    fresh, server_secret, method, path, body, status
):
    api = fresh
    dataspace_uri = _not_running_dataspace(api, GLOBAL_ONLY_PATH)

    response = api.client.request(
        method,
        path,
        params={"uri": dataspace_uri},
        json=body,
        headers=_auth(api, "alice"),
    )

    assert response.status_code == status, response.text
    assert server_secret not in response.text
    # Nothing was built for the EDC, so nothing was sent to it.
    assert FakeEDC.keys == []
    assert FakeEDC.health_checks == []
    assert FakeEDC.assets == {}
    assert not any(k.endswith(f"::{dataspace_uri}") for k in api.registry)


def test_test_connection_reports_the_unresolved_key(fresh, server_secret):
    api = fresh
    dataspace_uri = _not_running_dataspace(api, GLOBAL_ONLY_PATH)
    response = api.client.post(
        "/dataspace/test_connection",
        params={"uri": dataspace_uri},
        headers=_auth(api, "alice"),
    )
    assert response.json() == {"healthy": False, "reason": "connector not started"}


def test_rebuild_resolves_the_owners_key(fresh):
    api = fresh
    key = secrets.token_hex(16)
    api.user_vault("alice").storeSecret(MANAGEMENT_KEY_PATH, key)
    dataspace_uri = _not_running_dataspace(api, MANAGEMENT_KEY_PATH)
    try:
        response = api.client.post(
            "/dataspace/test_connection",
            params={"uri": dataspace_uri},
            headers=_auth(api, "alice"),
        )
    finally:
        api.user_vault("alice").deleteSecret(MANAGEMENT_KEY_PATH)
    assert response.json() == {"healthy": True}
    assert FakeEDC.keys == [key]


def test_rebuild_does_not_resolve_another_users_path(fresh):
    api = fresh
    api.user_vault("bob").storeSecret(MANAGEMENT_KEY_PATH, secrets.token_hex(16))
    dataspace_uri = _not_running_dataspace(api, MANAGEMENT_KEY_PATH)
    try:
        response = api.client.post(
            "/dataspace/test_connection",
            params={"uri": dataspace_uri},
            headers=_auth(api, "alice"),
        )
    finally:
        api.user_vault("bob").deleteSecret(MANAGEMENT_KEY_PATH)
    assert response.json()["healthy"] is False
    assert FakeEDC.keys == []


@pytest.mark.parametrize("username", [None, "", "  "])
def test_rebuild_without_username_raises(fresh, server_secret, username):
    api = fresh
    dataspace_uri = _not_running_dataspace(api, GLOBAL_ONLY_PATH)
    node = _in_graph(api, api.workspaces["alice"]).get_dataspace_node_by_uri(
        dataspace_uri
    )

    with pytest.raises(api.vault.VaultOwnerRequired):
        api.setup_dataspace.update_dataspace_node(
            node,
            replace=False,
            username=username,
            kg_connector=_in_graph(api, api.workspaces["alice"]),
        )
    with pytest.raises(api.vault.VaultOwnerRequired):
        api.setup_dataspace.load_dataspaces_for_current_graph(
            force=True,
            username=username,
            kg_connector=_in_graph(api, api.workspaces["alice"]),
        )
    with pytest.raises(api.vault.VaultOwnerRequired):
        api.vault.get_vault_for_username(username)

    assert FakeEDC.keys == []
    assert FakeEDC.health_checks == []


def test_a_healthy_dataspace_becomes_inactive_when_its_key_is_gone(fresh):
    api = fresh
    dataspace_uri = EX + "was-healthy"
    alice = api.user_vault("alice")
    alice.storeSecret(MANAGEMENT_KEY_PATH, secrets.token_hex(16))
    _create_dataspace(
        api, "alice", dataspace_uri, authenticationKeyPath=MANAGEMENT_KEY_PATH
    )
    kg = _in_graph(api, api.workspaces["alice"])
    assert str(kg.get_dataspace_node_by_uri(dataspace_uri).isActive) == "True"

    alice.deleteSecret(MANAGEMENT_KEY_PATH)
    _create_dataspace(
        api,
        "alice",
        dataspace_uri,
        overwrite=True,
        authenticationKeyPath=MANAGEMENT_KEY_PATH,
    )

    assert str(kg.get_dataspace_node_by_uri(dataspace_uri).isActive) == "False"
    assert not any(k.endswith(f"::{dataspace_uri}") for k in api.registry)
    response = api.client.post(
        "/dataspace/test_connection",
        params={"uri": dataspace_uri},
        headers=_auth(api, "alice"),
    )
    assert response.json() == {"healthy": False, "reason": "connector not started"}


def test_connection_route_does_not_report_starting_without_its_secret(
    fresh, server_secret
):
    api = fresh
    uri = EX + "connection"
    try:
        response = api.client.post(
            "/kg/connection",
            json={
                "uri": uri,
                "type": "mqtt",
                "host": "broker.invalid",
                "port": 1883,
                "passwordPath": GLOBAL_ONLY_PATH,
            },
            headers=_auth(api, "alice"),
        )
        registered = uri in api.setup_connectors.connections
    finally:
        api.setup_connectors.connections.pop(uri, None)
    assert response.status_code == 200, response.text
    assert response.json() == {"result": True}
    assert not registered


# ------------------------------------------------------------------- BE-14


def _delete_node(api, user, node_uri):
    response = api.client.delete(
        "/kg/node", params={"node_uri": node_uri}, headers=_auth(api, user)
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"result": True}


@pytest.mark.parametrize(
    "alice_dataspace",
    [EX + "alice-dataspace", EX + "bob-dataspace"],
    ids=["own-dataspace-uri", "same-dataspace-uri"],
)
def test_deleting_a_node_leaves_another_workspaces_offer_alone(fresh, alice_dataspace):
    """Alice deletes a node with the URI of an asset Bob published: Bob's
    offer stays in the EDC (before: every running dataspace connector of
    every workspace unpublished it)."""
    api = fresh
    for user in USERS:
        _in_graph(api, api.workspaces[user]).save_node(
            AbstractAsset(uri=PUBLISHED, label=f"{user}'s")
        )
    _create_dataspace(api, "alice", alice_dataspace)
    _create_dataspace(api, "bob", EX + "bob-dataspace")
    _publish(api, "bob", EX + "bob-dataspace", [PUBLISHED])
    offers = dict(FakeEDC.assets)
    assert offers
    FakeEDC.deleted.clear()

    _delete_node(api, "alice", PUBLISHED)

    assert FakeEDC.deleted == []
    assert FakeEDC.assets == offers


def test_deleting_a_published_node_unpublishes_it_once(published):
    """The node is unpublished through the caller's dataspace that lists it,
    and not through her other dataspaces."""
    api = published
    _create_dataspace(api, "alice", EX + "alice-other-dataspace")
    asset_id = edc_asset_id(PUBLISHED, api.dataspace_uri, api.workspaces["alice"])
    assert asset_id in FakeEDC.assets
    FakeEDC.deleted.clear()

    _delete_node(api, "alice", PUBLISHED)

    assert asset_id not in FakeEDC.assets
    assert FakeEDC.deleted == [contract_definition_id_for(asset_id), asset_id]


def test_deleting_a_node_unpublishes_it_from_the_callers_edc_only(fresh):
    """Both workspaces publish the same node URI in a dataspace with the same
    URI, on their own EDC: Alice's delete reaches her EDC only."""
    api = fresh
    dataspace_uri = EX + "dataspace"
    endpoints = {user: f"http://edc-{user}.invalid/management" for user in USERS}
    for user in USERS:
        _in_graph(api, api.workspaces[user]).save_node(
            AbstractAsset(uri=PUBLISHED, label=f"{user}'s")
        )
        _create_dataspace(api, user, dataspace_uri, endpoint=endpoints[user])
        _publish(api, user, dataspace_uri, [PUBLISHED])
    FakeEDC.deleted_at.clear()

    _delete_node(api, "alice", PUBLISHED)

    asset_id = edc_asset_id(PUBLISHED, dataspace_uri, api.workspaces["alice"])
    assert FakeEDC.deleted_at == [
        (endpoints["alice"], contract_definition_id_for(asset_id)),
        (endpoints["alice"], asset_id),
    ]


def test_a_failed_dataspace_read_deletes_nothing(published, monkeypatch):
    """If the caller's dataspaces cannot be read, the node and its place in
    the published list stay, and nothing is unpublished, so the delete can be
    retried. The answer is 503 without GraphDB's text (BE-32; it was 404
    with the error's text)."""
    from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
        GraphDBQueryError,
    )

    api = published

    def unavailable(*args, **kwargs):
        raise GraphDBQueryError("internal graphdb detail")

    monkeypatch.setattr(SINDITKGConnector, "get_dataspace_node_by_uri", unavailable)
    FakeEDC.deleted.clear()
    response = api.client.delete(
        "/kg/node", params={"node_uri": PUBLISHED}, headers=_auth(api, "alice")
    )
    monkeypatch.undo()

    assert response.status_code == 503
    assert "internal graphdb detail" not in response.text
    assert FakeEDC.deleted == []
    kg = _in_graph(api, api.workspaces["alice"])
    assert kg.load_node_by_uri(PUBLISHED) is not None
    listed = kg.get_dataspace_node_by_uri(api.dataspace_uri).dataspaceAssets
    assert PUBLISHED in {str(getattr(a, "uri", a)) for a in listed}


def test_a_failed_read_of_the_stored_dataspace_saves_nothing(published, monkeypatch):
    """BE-32 (review of !41): a replace whose read of the stored dataspace
    failed took it for a new one, saved it and cleared its published list.
    Now the read's error is the answer (504) and nothing is saved."""
    from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
        GraphDBTimeoutError,
    )

    api = published

    def timeout(*args, **kwargs):
        raise GraphDBTimeoutError("internal graphdb detail")

    monkeypatch.setattr(SINDITKGConnector, "get_dataspace_node_by_uri", timeout)
    response = api.client.post(
        "/dataspace/management",
        params={"overwrite": "true"},
        json=_dataspace_body(api.dataspace_uri, label="changed"),
        headers=_auth(api, "alice"),
    )
    monkeypatch.undo()

    assert response.status_code == 504, response.text
    assert "internal graphdb detail" not in response.text
    stored = _in_graph(api, api.workspaces["alice"]).get_dataspace_node_by_uri(
        api.dataspace_uri
    )
    assert str(stored.label) != "changed"
    assert PUBLISHED in {str(getattr(a, "uri", a)) for a in stored.dataspaceAssets}


# ------------------------------------------------------------------- BE-15


def _unpublish(api, user, dataspace_uri, node_uris):
    response = api.client.request(
        "DELETE",
        "/dataspace/publish",
        params={"uri": dataspace_uri},
        json={"node_uris": node_uris},
        headers=_auth(api, user),
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "alice_dataspace",
    [EX + "alice-dataspace", EX + "bob-dataspace"],
    ids=["own-dataspace-uri", "same-dataspace-uri"],
)
def test_two_workspaces_publish_one_node_uri_as_distinct_offers(fresh, alice_dataspace):
    """Bob and then Alice publish the same node URI to one EDC: each gets an
    asset and a contract definition of their own, and Alice's unpublish
    leaves Bob's offer (before: one asset id per node URI, so Alice's publish
    overwrote Bob's data address and her unpublish deleted his offer)."""
    api = fresh
    dataspaces = {"alice": alice_dataspace, "bob": EX + "bob-dataspace"}
    for user in ("bob", "alice"):
        _in_graph(api, api.workspaces[user]).save_node(
            AbstractAsset(uri=PUBLISHED, label=f"{user}'s")
        )
        _create_dataspace(api, user, dataspaces[user])
        _publish(api, user, dataspaces[user], [PUBLISHED])

    ids = {
        user: edc_asset_id(PUBLISHED, dataspaces[user], api.workspaces[user])
        for user in USERS
    }
    assert ids["alice"] != ids["bob"]
    assert set(FakeEDC.assets) == set(ids.values())
    for user, asset_id in ids.items():
        asset = FakeEDC.assets[asset_id]
        assert asset_belongs_to(
            asset, dataspaces[user], api.workspaces[user], strict=True
        )
        contract = FakeEDC.contracts[contract_definition_id_for(asset_id)]
        assert contract["assetsSelector"][0]["operandRight"] == asset_id
    assert len(FakeEDC.contracts) == 2
    bobs_offer = FakeEDC.assets[ids["bob"]]

    _unpublish(api, "alice", dataspaces["alice"], [PUBLISHED])

    assert set(FakeEDC.assets) == {ids["bob"]}
    assert FakeEDC.assets[ids["bob"]] == bobs_offer
    assert set(FakeEDC.contracts) == {contract_definition_id_for(ids["bob"])}


# ------------------------------------------------------------------- BE-21


def _store_published_dataspace(api, dataspace_uri, user="alice", **extra):
    """A dataspace of ``user`` with PUBLISHED published, written to the
    user's graph directly, as a running backend left it before a restart."""
    kg = _in_graph(api, api.workspaces[user])
    if user == "alice":
        _save_alice_nodes(api)
    else:
        kg.save_node(AbstractAsset(uri=PUBLISHED, label=f"{user}'s"))
    kg.save_node(
        DataspaceManagement(
            **_dataspace_body(
                dataspace_uri, dataspaceAssets=[URIRefNode(uri=PUBLISHED)], **extra
            )
        )
    )


def _callback_as(api, user, dataspace_uri, key=None, workspace=True):
    params = {"dataspace_uri": dataspace_uri, "node_uri": PUBLISHED}
    if workspace:
        params["workspace_uri"] = api.workspaces[user]
    return api.client.get(
        "/dataspace/node",
        params=params,
        headers={"X-Api-Key": key or api.callback_keys[user]},
    )


def _join_startup(api):
    loader = api.ds_endpoints._startup.loader
    loader.join(timeout=10)
    assert not loader.is_alive()


def _block_health_check(monkeypatch, endpoint):
    """Make the EDC at ``endpoint`` hang in its health check until
    ``release`` is set; ``entered`` is set when it is reached."""
    entered, release = threading.Event(), threading.Event()
    real = FakeEDC.health_check

    def health_check(self):
        if self.endpoint == endpoint:
            entered.set()
            assert release.wait(10)
        return real(self)

    monkeypatch.setattr(FakeEDC, "health_check", health_check)
    return entered, release


def test_callback_is_served_after_a_restart_without_a_user_request(fresh, monkeypatch):
    """The first callback, sent while the dataspace is still starting, waits
    for it instead of answering 404."""
    api = fresh
    dataspace_uri = EX + "restarted"
    _store_published_dataspace(api, dataspace_uri)
    entered, release = _block_health_check(monkeypatch, "http://edc.invalid/management")
    threading.Timer(0.3, release.set).start()

    with TestClient(api.app):
        response = _callback_as(api, "alice", dataspace_uri)
        _join_startup(api)

    assert entered.is_set()
    assert response.status_code == 200, response.text
    assert response.json()["uri"] == PUBLISHED
    _assert_bound_to_alice(api, dataspace_uri)
    # Loaded once: Alice's first request does not start it again.
    running = api.registry[f"{api.workspaces['alice']}::{dataspace_uri}"]
    assert api.client.get("/dataspace", headers=_auth(api, "alice")).status_code == 200
    assert api.registry[f"{api.workspaces['alice']}::{dataspace_uri}"] is running


def test_startup_tries_again_after_a_graphdb_error_page(fresh, monkeypatch):
    """GraphDB answering the node list with an error page is a failed read,
    not an empty workspace."""
    api = fresh
    dataspace_uri = EX + "graphdb-late"
    _store_published_dataspace(api, dataspace_uri)
    monkeypatch.setattr(api.setup_dataspace, "STARTUP_RETRY_DELAYS", (0, 0))
    real = api.kg_service.graph_query
    error_pages = [2]

    def graph_query(query, accept):
        if "SELECT DISTINCT ?node" in query and error_pages[0]:
            error_pages[0] -= 1
            return "Service Unavailable\n"
        return real(query, accept)

    monkeypatch.setattr(api.kg_service, "graph_query", graph_query)

    with TestClient(api.app):
        _join_startup(api)
        response = _callback_as(api, "alice", dataspace_uri)

    assert error_pages == [0]
    assert response.status_code == 200, response.text


def test_one_failing_dataspace_does_not_stop_the_others(fresh, monkeypatch):
    """A dataspace whose key is not in the owner's vault, and one whose EDC
    fails unexpectedly, are left out (and tried again); the others start."""
    api = fresh
    dataspace_uri = EX + "fine"
    _store_published_dataspace(api, dataspace_uri)
    alice_kg = _in_graph(api, api.workspaces["alice"])
    alice_kg.save_node(
        DataspaceManagement(
            **_dataspace_body(EX + "no-key", sinditCallbackKeyPath="not/in/vault")
        )
    )
    alice_kg.save_node(
        DataspaceManagement(
            **_dataspace_body(EX + "broken-edc", endpoint="http://broken.invalid")
        )
    )
    monkeypatch.setattr(api.setup_dataspace, "STARTUP_RETRY_DELAYS", (0,))
    real_health_check = FakeEDC.health_check

    def health_check(self):
        if self.endpoint == "http://broken.invalid":
            raise RuntimeError("unexpected EDC failure")
        return real_health_check(self)

    monkeypatch.setattr(FakeEDC, "health_check", health_check)
    attempts = []
    real_start = api.setup_dataspace.start_missing_dataspaces

    def counted(username, kg_connector, stop=None):
        attempts.append(kg_connector.get_graph_uri())
        return real_start(username, kg_connector, stop=stop)

    monkeypatch.setattr(api.setup_dataspace, "start_missing_dataspaces", counted)

    with TestClient(api.app):
        _join_startup(api)
        response = _callback_as(api, "alice", dataspace_uri)

    assert response.status_code == 200, response.text
    assert set(api.registry) == {f"{api.workspaces['alice']}::{dataspace_uri}"}
    assert attempts.count(api.workspaces["alice"]) == 2  # tried again once
    assert attempts.count(api.workspaces["bob"]) == 1
    assert alice_kg.get_dataspace_node_by_uri(EX + "no-key").isActive is False


def test_an_unreachable_edc_is_started_and_synced_again(fresh, monkeypatch):
    api = fresh
    dataspace_uri = EX + "edc-late"
    _store_published_dataspace(api, dataspace_uri)
    monkeypatch.setattr(api.setup_dataspace, "STARTUP_RETRY_DELAYS", (0,))
    down = [1]
    real = FakeEDC.health_check

    def health_check(self):
        real(self)
        if down[0]:
            down[0] -= 1
            return False
        return True

    monkeypatch.setattr(FakeEDC, "health_check", health_check)

    with TestClient(api.app):
        _join_startup(api)

    key = f"{api.workspaces['alice']}::{dataspace_uri}"
    assert api.registry[key].is_connected
    assert key not in api.setup_dataspace._incomplete
    assert len(FakeEDC.health_checks) == 2
    assert set(FakeEDC.assets) == {
        edc_asset_id(PUBLISHED, dataspace_uri, api.workspaces["alice"])
    }


def test_a_stalled_workspace_does_not_hold_up_another(fresh, monkeypatch):
    api = fresh
    _store_published_dataspace(api, EX + "stalled", endpoint="http://stalled.invalid")
    _store_published_dataspace(api, EX + "bobs", user="bob")
    entered, release = _block_health_check(monkeypatch, "http://stalled.invalid")
    try:
        with TestClient(api.app):
            assert entered.wait(10)
            response = _callback_as(api, "bob", EX + "bobs")
            assert response.status_code == 200, response.text
            assert response.json()["label"] == "bob's"
            release.set()
            _join_startup(api)
    finally:
        release.set()


def test_a_partial_load_is_tried_again_by_a_later_request(fresh, monkeypatch):
    api = fresh
    dataspace_uri = EX + "key-later"
    _store_published_dataspace(
        api, dataspace_uri, sinditCallbackKeyPath="dataspace/key-later"
    )
    monkeypatch.setattr(api.setup_dataspace, "LAZY_RETRY_INTERVAL", 0)

    assert api.client.get("/dataspace", headers=_auth(api, "alice")).status_code == 200
    assert api.registry == {}
    api.user_vault("alice").storeSecret("dataspace/key-later", "a-key-for-the-test")
    try:
        api.client.get("/dataspace", headers=_auth(api, "alice"))
        _assert_bound_to_alice(api, dataspace_uri)
    finally:
        api.user_vault("alice").deleteSecret("dataspace/key-later")


def test_a_failed_load_is_tried_again_by_the_next_request(fresh):
    api = fresh
    dataspace_uri = EX + "lazy"
    _store_published_dataspace(api, dataspace_uri)

    api.kg_service.failure = ConnectionError("GraphDB is not up yet")
    api.client.get("/dataspace", headers=_auth(api, "alice"))
    api.kg_service.failure = None
    assert api.registry == {}

    assert api.client.get("/dataspace", headers=_auth(api, "alice")).status_code == 200
    _assert_bound_to_alice(api, dataspace_uri)


def test_startup_reads_every_page_of_dataspaces(fresh, monkeypatch):
    api = fresh
    _store_published_dataspace(api, EX + "page-1")
    _store_published_dataspace(api, EX + "page-2")
    monkeypatch.setattr(api.setup_dataspace, "DATASPACE_PAGE_SIZE", 1)

    with TestClient(api.app):
        _join_startup(api)
        response = _callback_as(api, "alice", EX + "page-2")

    assert response.status_code == 200, response.text
    assert len(api.registry) == 2


def test_a_dataspace_deleted_after_it_was_listed_is_not_started(fresh, monkeypatch):
    api = fresh
    dataspace_uri = EX + "deleted"
    _store_published_dataspace(api, dataspace_uri)
    alice_kg = _in_graph(api, api.workspaces["alice"])
    real = api.setup_dataspace._list_dataspace_uris

    def listed_then_deleted(kg_connector, stop=None):
        uris = real(kg_connector, stop)
        alice_kg.delete_node(dataspace_uri)
        return uris

    monkeypatch.setattr(
        api.setup_dataspace, "_list_dataspace_uris", listed_then_deleted
    )

    assert api.setup_dataspace.start_missing_dataspaces("alice", alice_kg)
    assert api.registry == {}


def test_startup_loads_a_bounded_number_of_workspaces_at_once(fresh, monkeypatch):
    api = fresh
    monkeypatch.setattr(api.setup_dataspace, "STARTUP_WORKERS", 1)
    lock, active, most, seen = threading.Lock(), [0], [0], []
    real = api.setup_dataspace.start_missing_dataspaces

    def counted(username, kg_connector, stop=None):
        with lock:
            active[0] += 1
            most[0] = max(most[0], active[0])
            seen.append(username)
        time.sleep(0.05)
        try:
            return real(username, kg_connector, stop=stop)
        finally:
            with lock:
                active[0] -= 1

    monkeypatch.setattr(api.setup_dataspace, "start_missing_dataspaces", counted)

    with TestClient(api.app):
        _join_startup(api)

    stored = api.workspace_service.stored_workspaces()
    assert sorted(seen) == sorted(username for username, _ in stored)
    assert most == [1]


def test_callback_without_workspace_chooses_by_key(fresh):
    """Two workspaces run a dataspace with the same URI: an older offer's
    callback (no ``workspace_uri``) gets the workspace whose key it sends,
    and nothing when the key does not single one out."""
    api = fresh
    dataspace_uri = EX + "shared-uri"
    for user in USERS:
        _store_published_dataspace(api, dataspace_uri, user=user)
        api.client.get("/dataspace", headers=_auth(api, user))

    bob = _callback_as(api, "bob", dataspace_uri, workspace=False)
    assert bob.status_code == 200, bob.text
    assert bob.json()["label"] == "bob's"
    alice = _callback_as(api, "alice", dataspace_uri, workspace=False)
    assert alice.status_code == 200, alice.text
    assert alice.json()["label"] == "published"

    vault = api.user_vault("bob")
    vault.storeSecret(CALLBACK_KEY_PATH, api.callback_keys["alice"])
    try:
        api.client.post(
            "/dataspace/management",
            params={"overwrite": "true"},
            json=_dataspace_body(dataspace_uri),
            headers=_auth(api, "bob"),
        )
        same_key = _callback_as(api, "alice", dataspace_uri, workspace=False)
        assert same_key.status_code == 404
    finally:
        vault.storeSecret(CALLBACK_KEY_PATH, api.callback_keys["bob"])


def test_shutdown_stops_a_loader_between_dataspaces(fresh, monkeypatch):
    api = fresh
    _store_published_dataspace(api, EX + "a-first", endpoint="http://first.invalid")
    _store_published_dataspace(api, EX + "b-second")
    entered, release = _block_health_check(monkeypatch, "http://first.invalid")
    try:
        with TestClient(api.app):
            assert entered.wait(10)
        release.set()
        _join_startup(api)
    finally:
        release.set()

    assert set(api.registry) == {f"{api.workspaces['alice']}::{EX}a-first"}


def test_shutdown_stops_waiting_loaders(fresh, monkeypatch):
    api = fresh
    _in_graph(api, api.workspaces["alice"]).save_node(
        DataspaceManagement(
            **_dataspace_body(EX + "no-key", sinditCallbackKeyPath="not/in/vault")
        )
    )
    monkeypatch.setattr(api.setup_dataspace, "STARTUP_RETRY_DELAYS", (3600,))

    with TestClient(api.app):
        pass

    _join_startup(api)


def test_callback_answers_503_while_its_workspace_is_still_starting(fresh, monkeypatch):
    api = fresh
    dataspace_uri = EX + "slow-start"
    _store_published_dataspace(api, dataspace_uri)
    monkeypatch.setattr(api.ds_endpoints, "CALLBACK_STARTUP_WAIT", 0.1)
    entered, release = _block_health_check(monkeypatch, "http://edc.invalid/management")
    try:
        with TestClient(api.app):
            assert entered.wait(10)
            response = _callback_as(api, "alice", dataspace_uri)
            assert response.status_code == 503
            assert response.headers["Retry-After"]
            release.set()
            _join_startup(api)
            assert _callback_as(api, "alice", dataspace_uri).status_code == 200
    finally:
        release.set()


def test_callback_without_workspace_waits_until_every_workspace_started(
    fresh, monkeypatch
):
    """Bob's dataspace with the same URI and the same key is still starting:
    an older offer's callback is not served from Alice's meanwhile."""
    api = fresh
    dataspace_uri = EX + "shared-while-starting"
    _store_published_dataspace(api, dataspace_uri)
    _store_published_dataspace(
        api, dataspace_uri, user="bob", endpoint="http://bobs.invalid"
    )
    monkeypatch.setattr(api.ds_endpoints, "CALLBACK_STARTUP_WAIT", 0.1)
    vault = api.user_vault("bob")
    vault.storeSecret(CALLBACK_KEY_PATH, api.callback_keys["alice"])
    entered, release = _block_health_check(monkeypatch, "http://bobs.invalid")
    try:
        with TestClient(api.app):
            assert entered.wait(10)
            startup = api.ds_endpoints._startup
            assert startup.first_attempts[api.workspaces["alice"]].wait(10)
            assert f"{api.workspaces['alice']}::{dataspace_uri}" in api.registry
            legacy = _callback_as(api, "alice", dataspace_uri, workspace=False)
            assert legacy.status_code == 503
            release.set()
            _join_startup(api)
            legacy = _callback_as(api, "alice", dataspace_uri, workspace=False)
            assert legacy.status_code == 404  # the key names no single one
    finally:
        release.set()
        vault.storeSecret(CALLBACK_KEY_PATH, api.callback_keys["bob"])


def test_a_failed_forced_reload_is_tried_again_by_requests(fresh, monkeypatch):
    api = fresh
    dataspace_uri = EX + "forced"
    key_path = "dataspace/forced"
    _store_published_dataspace(api, dataspace_uri, sinditCallbackKeyPath=key_path)
    vault = api.user_vault("alice")
    alice_kg = _in_graph(api, api.workspaces["alice"])
    monkeypatch.setattr(api.setup_dataspace, "LAZY_RETRY_INTERVAL", 0)
    vault.storeSecret(key_path, "a-key-for-the-test")
    try:
        api.client.get("/dataspace", headers=_auth(api, "alice"))
        assert api.workspaces["alice"] in api.loaded
        vault.deleteSecret(key_path)
        api.setup_dataspace.load_dataspaces_for_current_graph(
            force=True, username="alice", kg_connector=alice_kg
        )
        assert api.registry == {}
        assert api.workspaces["alice"] not in api.loaded

        vault.storeSecret(key_path, "a-key-for-the-test")
        api.client.get("/dataspace", headers=_auth(api, "alice"))
        _assert_bound_to_alice(api, dataspace_uri)
    finally:
        vault.deleteSecret(key_path)


def test_a_sync_that_failed_to_publish_is_tried_again(fresh, monkeypatch):
    api = fresh
    dataspace_uri = EX + "publish-late"
    _store_published_dataspace(api, dataspace_uri)
    monkeypatch.setattr(api.setup_dataspace, "STARTUP_RETRY_DELAYS", (0,))
    failures = [1]
    real = FakeEDC.create_asset

    def create_asset(self, payload, may_replace=None):
        if failures[0]:
            failures[0] -= 1
            raise EDCManagementClientError("EDC answered 500")
        return real(self, payload, may_replace)

    monkeypatch.setattr(FakeEDC, "create_asset", create_asset)

    with TestClient(api.app):
        _join_startup(api)

    key = f"{api.workspaces['alice']}::{dataspace_uri}"
    assert failures == [0]
    assert key not in api.setup_dataspace._incomplete
    assert set(FakeEDC.assets) == {
        edc_asset_id(PUBLISHED, dataspace_uri, api.workspaces["alice"])
    }


def test_unpublish_waits_for_a_running_startup_sync(fresh, monkeypatch):
    """The startup sync read the published list before the unpublish: the
    unpublish waits for it, so the offer it republishes is removed."""
    api = fresh
    dataspace_uri = EX + "unpublish-during-sync"
    _store_published_dataspace(api, dataspace_uri)
    entered, release = threading.Event(), threading.Event()
    real = FakeEDC.create_asset

    def create_asset(self, payload, may_replace=None):
        entered.set()
        assert release.wait(10)
        return real(self, payload, may_replace)

    monkeypatch.setattr(FakeEDC, "create_asset", create_asset)
    responses = []

    def unpublish():
        responses.append(
            api.client.request(
                "DELETE",
                "/dataspace/publish",
                params={"uri": dataspace_uri},
                json={"node_uris": [PUBLISHED]},
                headers=_auth(api, "alice"),
            )
        )

    try:
        with TestClient(api.app):
            assert entered.wait(10)
            request = threading.Thread(target=unpublish)
            request.start()
            request.join(timeout=0.3)
            assert request.is_alive()  # waits for the sync
            release.set()
            request.join(timeout=10)
            _join_startup(api)
    finally:
        release.set()

    assert responses[0].status_code == 200, responses[0].text
    assert responses[0].json()["unpublished"] == [PUBLISHED]
    assert FakeEDC.assets == {}


def test_graphdb_http_errors_are_not_empty_answers(monkeypatch):
    """A GraphDB error response (here 503 without a body) raises instead of
    reading as no dataspaces or as a deleted node."""
    import requests

    from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
        GraphDBPersistenceService,
        GraphDBQueryError,
    )

    service = GraphDBPersistenceService("graphdb.invalid", "7200", "sindit")
    error = requests.Response()
    error.status_code = 503
    error._content = b""
    service._GraphDBPersistenceService__client_api.post = lambda *a, **k: error
    kg = SINDITKGConnector(service).for_graph(EX + "workspace")

    with pytest.raises(GraphDBQueryError, match="HTTP 503"):
        kg.get_dataspace_node_uris(limit=10)
    with pytest.raises(GraphDBQueryError):
        kg.get_dataspace_node_by_uri(EX + "dataspace")


def test_callback_without_workspace_is_refused_while_a_workspace_is_unlisted(
    fresh, monkeypatch
):
    """Bob's dataspaces could not be listed: he may run the same dataspace URI
    with the same key, so an older offer's callback is not resolved."""
    api = fresh
    dataspace_uri = EX + "bob-unlisted"
    _store_published_dataspace(api, dataspace_uri)
    monkeypatch.setattr(api.setup_dataspace, "STARTUP_RETRY_DELAYS", ())
    real = api.kg_service.graph_query

    def graph_query(query, accept):
        if "SELECT DISTINCT ?node" in query and api.workspaces["bob"] in query:
            return "Service Unavailable\n"
        return real(query, accept)

    monkeypatch.setattr(api.kg_service, "graph_query", graph_query)

    with TestClient(api.app):
        _join_startup(api)
        legacy = _callback_as(api, "alice", dataspace_uri, workspace=False)
        named = _callback_as(api, "alice", dataspace_uri)

    assert legacy.status_code == 503
    assert named.status_code == 200, named.text


def test_a_failed_forced_read_is_tried_again_by_the_next_request(fresh):
    api = fresh
    dataspace_uri = EX + "forced-read"
    _store_published_dataspace(api, dataspace_uri)
    alice_kg = _in_graph(api, api.workspaces["alice"])
    api.client.get("/dataspace", headers=_auth(api, "alice"))
    assert api.workspaces["alice"] in api.loaded

    api.kg_service.failure = ConnectionError("GraphDB is not up yet")
    api.setup_dataspace.load_dataspaces_for_current_graph(
        force=True, username="alice", kg_connector=alice_kg
    )
    api.kg_service.failure = None
    assert api.workspaces["alice"] not in api.loaded


def test_a_dataspace_deleted_between_pages_hides_no_later_one(fresh, monkeypatch):
    api = fresh
    for name in ("p1", "p2", "p3"):
        _store_published_dataspace(api, EX + name)
    alice_kg = _in_graph(api, api.workspaces["alice"])
    monkeypatch.setattr(api.setup_dataspace, "DATASPACE_PAGE_SIZE", 1)
    real = SINDITKGConnector.get_dataspace_node_uris
    pages = []

    def deleting_after_first_page(self, *args, **kwargs):
        page = real(self, *args, **kwargs)
        pages.append(page)
        if len(pages) == 1:
            alice_kg.delete_node(EX + "p1")
        return page

    monkeypatch.setattr(
        SINDITKGConnector, "get_dataspace_node_uris", deleting_after_first_page
    )

    assert api.setup_dataspace.start_missing_dataspaces("alice", alice_kg)
    assert {key.split("::")[1] for key in api.registry} == {EX + "p2", EX + "p3"}


def test_test_connection_waits_for_another_change_of_the_dataspace(fresh):
    api = fresh
    dataspace_uri = EX + "tested"
    _store_published_dataspace(api, dataspace_uri)
    api.client.get("/dataspace", headers=_auth(api, "alice"))
    responses = []

    def test_connection():
        responses.append(
            api.client.post(
                "/dataspace/test_connection",
                params={"uri": dataspace_uri},
                headers=_auth(api, "alice"),
            )
        )

    lock = api.setup_dataspace.dataspace_lock(api.workspaces["alice"], dataspace_uri)
    request = threading.Thread(target=test_connection)
    with lock:
        request.start()
        request.join(timeout=0.3)
        assert request.is_alive()
    request.join(timeout=10)
    assert responses[0].status_code == 200, responses[0].text
    assert responses[0].json() == {"healthy": True}


def test_callback_without_workspace_is_refused_while_a_listed_one_starts(
    fresh, monkeypatch
):
    """Bob's dataspaces were listed on a retry, but his dataspace with the
    same URI and key is not running yet: an older offer's callback is not
    served from Alice's meanwhile."""
    api = fresh
    dataspace_uri = EX + "listed-on-retry"
    _store_published_dataspace(api, dataspace_uri)
    _store_published_dataspace(
        api, dataspace_uri, user="bob", endpoint="http://bobs-retry.invalid"
    )
    monkeypatch.setattr(api.setup_dataspace, "STARTUP_RETRY_DELAYS", (0,))
    real = api.kg_service.graph_query
    error_pages = [1]

    def graph_query(query, accept):
        if (
            "SELECT DISTINCT ?node" in query
            and api.workspaces["bob"] in query
            and error_pages[0]
        ):
            error_pages[0] -= 1
            return "Service Unavailable\n"
        return real(query, accept)

    monkeypatch.setattr(api.kg_service, "graph_query", graph_query)
    vault = api.user_vault("bob")
    vault.storeSecret(CALLBACK_KEY_PATH, api.callback_keys["alice"])
    entered, release = _block_health_check(monkeypatch, "http://bobs-retry.invalid")
    try:
        with TestClient(api.app):
            assert entered.wait(10)  # Bob's retry, after his listing
            assert error_pages == [0]
            startup = api.ds_endpoints._startup
            assert startup.first_attempts[api.workspaces["alice"]].wait(10)
            legacy = _callback_as(api, "alice", dataspace_uri, workspace=False)
            assert legacy.status_code == 503
            release.set()
            _join_startup(api)
            legacy = _callback_as(api, "alice", dataspace_uri, workspace=False)
            assert legacy.status_code == 404  # the key names no single one
    finally:
        release.set()
        vault.storeSecret(CALLBACK_KEY_PATH, api.callback_keys["bob"])


def test_deleting_a_dataspace_that_never_started_frees_its_uri(fresh):
    api = fresh
    dataspace_uri = EX + "never-started"
    _store_published_dataspace(api, dataspace_uri, sinditCallbackKeyPath="not/in/vault")
    _store_published_dataspace(api, dataspace_uri, user="bob")
    for user in USERS:
        api.client.get("/dataspace", headers=_auth(api, user))
    assert _callback_as(api, "bob", dataspace_uri, workspace=False).status_code == (503)

    response = api.client.delete(
        "/dataspace/management",
        params={"uri": dataspace_uri},
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200, response.text

    legacy = _callback_as(api, "bob", dataspace_uri, workspace=False)
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["label"] == "bob's"


def test_a_delete_during_a_failed_start_leaves_no_pending_mark(fresh, monkeypatch):
    """The start's outcome is recorded before its lock is released, so the
    delete that waited for it is not undone and Bob's callback is served."""
    api = fresh
    dataspace_uri = EX + "deleted-while-starting"
    _store_published_dataspace(api, dataspace_uri, sinditCallbackKeyPath="not/in/vault")
    _store_published_dataspace(api, dataspace_uri, user="bob")
    api.client.get("/dataspace", headers=_auth(api, "bob"))
    alice_kg = _in_graph(api, api.workspaces["alice"])
    entered, release = threading.Event(), threading.Event()
    real = api.setup_dataspace.update_dataspace_node

    def paused(*args, **kwargs):
        result = real(*args, **kwargs)
        entered.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(api.setup_dataspace, "update_dataspace_node", paused)
    start = threading.Thread(
        target=api.setup_dataspace.start_missing_dataspaces, args=("alice", alice_kg)
    )
    deleted = []

    def delete():
        deleted.append(
            api.client.delete(
                "/dataspace/management",
                params={"uri": dataspace_uri},
                headers=_auth(api, "alice"),
            )
        )

    try:
        start.start()
        assert entered.wait(10)
        request = threading.Thread(target=delete)
        request.start()
        request.join(timeout=0.3)
        assert request.is_alive()  # waits for the start's lock
        release.set()
        start.join(timeout=10)
        request.join(timeout=10)
    finally:
        release.set()

    assert deleted[0].status_code == 200, deleted[0].text
    assert not api.setup_dataspace.dataspace_ownership_unknown(dataspace_uri)
    legacy = _callback_as(api, "bob", dataspace_uri, workspace=False)
    assert legacy.status_code == 200, legacy.text


def test_a_removed_dataspace_counts_as_not_started_at_once(fresh, monkeypatch):
    """While a removed connector stops, a callback without a workspace for
    its URI is not resolved to another workspace's dataspace."""
    api = fresh
    dataspace_uri = EX + "removed"
    for user in USERS:
        _store_published_dataspace(api, dataspace_uri, user=user)
        api.client.get("/dataspace", headers=_auth(api, user))
    connector = api.registry[f"{api.workspaces['alice']}::{dataspace_uri}"]
    seen = []
    real_stop = connector.stop

    def stop(**kwargs):
        seen.append(api.setup_dataspace.legacy_callback_candidates(dataspace_uri))
        return real_stop(**kwargs)

    monkeypatch.setattr(connector, "stop", stop)

    api.setup_dataspace.remove_dataspace_node(
        dataspace_uri, workspace_uri=api.workspaces["alice"]
    )

    assert seen == [None]
    assert _callback_as(api, "bob", dataspace_uri, workspace=False).status_code == (503)


# ------------------------------------------------------------------- BE-20


def _delete_dataspace(api, user, dataspace_uri):
    response = api.client.delete(
        "/dataspace/management",
        params={"uri": dataspace_uri},
        headers=_auth(api, user),
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"result": True}


def _stored_dataspace(api, user, dataspace_uri):
    try:
        node = _in_graph(api, api.workspaces[user]).get_dataspace_node_by_uri(
            dataspace_uri
        )
    except Exception:  # noqa: BLE001
        return None
    return node if isinstance(node, DataspaceManagement) else None


def _listed(api, user, dataspace_uri):
    node = _stored_dataspace(api, user, dataspace_uri)
    return {str(getattr(a, "uri", a)) for a in node.dataspaceAssets or []}


def _old_offer(api, user, dataspace_uri):
    """An offer of PUBLISHED under its id before decision 4, as ``user``'s
    dataspace published it."""
    asset = build_http_asset(
        types.SimpleNamespace(uri=PUBLISHED),
        sindit_api_base_url="http://sindit.invalid:9017",
        dataspace_uri=dataspace_uri,
        workspace_uri=api.workspaces[user],
    )
    asset["@id"] = asset["dataAddress"]["name"] = legacy_edc_asset_id(PUBLISHED)
    FakeEDC.assets[asset["@id"]] = asset
    FakeEDC.contracts[contract_definition_id_for(asset["@id"])] = {}
    return asset


def test_delete_withdraws_the_dataspaces_offers(published):
    """Before: the delete looked the connector up by the bare URI, never
    found it, and the offers stayed in the EDC catalog."""
    api = published
    asset_id = edc_asset_id(PUBLISHED, api.dataspace_uri, api.workspaces["alice"])
    assert set(FakeEDC.assets) == {asset_id}

    _delete_dataspace(api, "alice", api.dataspace_uri)

    assert FakeEDC.assets == {}
    assert FakeEDC.contracts == {}
    assert _stored_dataspace(api, "alice", api.dataspace_uri) is None
    assert not any(k.endswith(f"::{api.dataspace_uri}") for k in api.registry)


@pytest.mark.parametrize("old_offer_of", ["alice", "bob"])
def test_delete_on_a_cold_registry_withdraws_only_its_own_offers(fresh, old_offer_of):
    """After a restart, before anything runs: Alice's delete withdraws her
    dataspace's offers (also one under the old id) without starting or
    syncing a dataspace. Bob's offers of the same node, from a dataspace with
    the same URI on the same EDC, stay."""
    api = fresh
    dataspace_uri = EX + "dataspace"
    for user in USERS:
        _in_graph(api, api.workspaces[user]).save_node(
            AbstractAsset(uri=PUBLISHED, label=f"{user}'s")
        )
        _create_dataspace(api, user, dataspace_uri)
        _publish(api, user, dataspace_uri, [PUBLISHED])
    old = _old_offer(api, old_offer_of, dataspace_uri)
    bobs_id = edc_asset_id(PUBLISHED, dataspace_uri, api.workspaces["bob"])
    kept = {bobs_id: FakeEDC.assets[bobs_id]}
    if old_offer_of == "bob":
        kept[old["@id"]] = old
    api.registry.clear()
    api.loaded.clear()
    FakeEDC.health_checks.clear()

    _delete_dataspace(api, "alice", dataspace_uri)

    assert FakeEDC.assets == kept
    assert set(FakeEDC.contracts) == {contract_definition_id_for(i) for i in kept}
    assert _stored_dataspace(api, "alice", dataspace_uri) is None
    assert _stored_dataspace(api, "bob", dataspace_uri) is not None
    # Nothing was started or synced, in either workspace.
    assert FakeEDC.health_checks == []
    assert api.registry == {}
    assert api.loaded == set()


def test_delete_keeps_an_asset_with_a_contract_agreement(published):
    """Agreements are never deleted (decision 11): the asset stays,
    no longer offered."""
    api = published
    asset_id = edc_asset_id(PUBLISHED, api.dataspace_uri, api.workspaces["alice"])
    FakeEDC.agreed.add(asset_id)

    _delete_dataspace(api, "alice", api.dataspace_uri)

    assert set(FakeEDC.assets) == {asset_id}
    assert FakeEDC.contracts == {}


def test_delete_goes_on_when_the_edc_cannot_be_reached(published, monkeypatch):
    api = published
    offers = dict(FakeEDC.assets)

    def unreachable(self, asset_id):
        raise EDCManagementClientError("EDC request failed: HTTP 503")

    monkeypatch.setattr(FakeEDC, "get_asset", unreachable)

    _delete_dataspace(api, "alice", api.dataspace_uri)

    assert FakeEDC.assets == offers
    assert _stored_dataspace(api, "alice", api.dataspace_uri) is None
    assert not api.setup_dataspace.dataspace_ownership_unknown(api.dataspace_uri)


@pytest.mark.parametrize("owners_key", [False, True])
def test_delete_resolves_only_the_owners_key(fresh, server_secret, owners_key):
    """A dataspace that does not run is cleaned up with the management key
    from its owner's vault; a path only the global vault has (BE-06) builds
    nothing, so nothing is sent to its EDC."""
    api = fresh
    dataspace_uri = EX + "not-running"
    key = secrets.token_hex(16)
    path = MANAGEMENT_KEY_PATH if owners_key else GLOBAL_ONLY_PATH
    if owners_key:
        api.user_vault("alice").storeSecret(MANAGEMENT_KEY_PATH, key)
    _store_published_dataspace(api, dataspace_uri, authenticationKeyPath=path)
    try:
        _delete_dataspace(api, "alice", dataspace_uri)
    finally:
        if owners_key:
            api.user_vault("alice").deleteSecret(MANAGEMENT_KEY_PATH)

    assert FakeEDC.keys == ([key] if owners_key else [])
    assert server_secret not in FakeEDC.keys
    assert _stored_dataspace(api, "alice", dataspace_uri) is None


# ------------------------------------------------------------------- BE-63


def _publish_response(api, user, dataspace_uri, node_uris):
    response = api.client.post(
        "/dataspace/publish",
        params={"uri": dataspace_uri},
        json={"node_uris": node_uris},
        headers=_auth(api, user),
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_publish_with_an_invalid_uri_stores_nothing_and_reports_it(published):
    """Before: the list was saved first, so a mistyped URI was listed as
    published, and the request failed with 500 (or claimed success)."""
    api = published
    offers = dict(FakeEDC.assets)
    invalid, missing = "not a uri", EX + "missing"

    result = _publish_response(api, "alice", api.dataspace_uri, [invalid, missing])

    assert result == {
        "requested": [invalid, missing],
        "published": [],
        "failed": {invalid: "invalid URI", missing: "not found"},
    }
    assert _listed(api, "alice", api.dataspace_uri) == {PUBLISHED}
    assert FakeEDC.assets == offers


@pytest.mark.parametrize("running", [True, False], ids=["running", "rebuilt"])
def test_publish_lists_only_what_the_edc_accepted(fresh, monkeypatch, running):
    api = fresh
    dataspace_uri = EX + "alice-dataspace"
    _save_alice_nodes(api)
    _create_dataspace(api, "alice", dataspace_uri)
    if not running:
        api.registry.clear()
    real = FakeEDC.create_asset

    def create_asset(self, payload, may_replace=None):
        if payload["@id"] == edc_asset_id(
            UNPUBLISHED, dataspace_uri, api.workspaces["alice"]
        ):
            raise EDCManagementClientError("Failed to create asset: HTTP 500")
        return real(self, payload, may_replace)

    monkeypatch.setattr(FakeEDC, "create_asset", create_asset)

    result = _publish_response(api, "alice", dataspace_uri, [PUBLISHED, UNPUBLISHED])

    assert result["published"] == [PUBLISHED]
    assert result["failed"] == {UNPUBLISHED: "EDC publish failed"}
    assert _listed(api, "alice", dataspace_uri) == {PUBLISHED}


def _unpublish_response(api, user, dataspace_uri, node_uris):
    return api.client.request(
        "DELETE",
        "/dataspace/publish",
        params={"uri": dataspace_uri},
        json={"node_uris": node_uris},
        headers=_auth(api, user),
    )


def test_unpublish_keeps_an_asset_with_a_contract_agreement(published):
    """Decision 11 (BE-73): the contract definition goes, the asset stays for
    the agreement and is not listed as unpublished."""
    api = published
    asset_id = edc_asset_id(PUBLISHED, api.dataspace_uri, api.workspaces["alice"])
    FakeEDC.agreed.add(asset_id)

    response = _unpublish_response(api, "alice", api.dataspace_uri, [PUBLISHED])

    assert response.status_code == 200
    assert response.json()["unpublished"] == []
    assert response.json()["failed"] == {PUBLISHED: "agreements kept"}
    assert asset_id in FakeEDC.assets
    assert contract_definition_id_for(asset_id) not in FakeEDC.contracts


def test_a_failed_withdrawal_does_not_stop_the_others(published, monkeypatch, caplog):
    """The first node's contract definition cannot be deleted: the second
    node's offer is still withdrawn, and the first is reported in ``failed``
    (B3.4c; before: the request answered 502 and nothing told which node
    failed)."""
    api = published
    _publish(api, "alice", api.dataspace_uri, [UNPUBLISHED])
    first, second = (
        edc_asset_id(u, api.dataspace_uri, api.workspaces["alice"])
        for u in (PUBLISHED, UNPUBLISHED)
    )
    real = FakeEDC.delete_contract_definition

    def delete_contract_definition(self, cd_id, strict=False):
        if cd_id == contract_definition_id_for(first):
            raise EDCManagementClientError("Failed to delete: HTTP 500")
        return real(self, cd_id, strict)

    monkeypatch.setattr(
        FakeEDC, "delete_contract_definition", delete_contract_definition
    )

    with caplog.at_level(logging.DEBUG):
        response = _unpublish_response(
            api, "alice", api.dataspace_uri, [PUBLISHED, UNPUBLISHED]
        )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "requested": [PUBLISHED, UNPUBLISHED],
        "unpublished": [UNPUBLISHED],
        "failed": {PUBLISHED: "EDC unpublish failed"},
    }
    # The URI a caller sent is not logged (B4.2), nor the EDC's text.
    assert PUBLISHED not in caplog.text
    assert "HTTP 500" not in response.text
    assert first in FakeEDC.assets
    assert second not in FakeEDC.assets
    assert _listed(api, "alice", api.dataspace_uri) == set()


def _foreign_offer(api, node_uri, owner="workspace"):
    """An asset at Alice's id for ``node_uri`` whose data address names
    another workspace (``owner="dataspace"``: another dataspace)."""
    asset = build_http_asset(
        AbstractAsset(uri=node_uri),
        sindit_api_base_url="http://sindit.invalid:9017",
        dataspace_uri=(
            EX + "other-dataspace" if owner == "dataspace" else api.dataspace_uri
        ),
        workspace_uri=api.workspaces["bob" if owner == "workspace" else "alice"],
    )
    asset_id = edc_asset_id(node_uri, api.dataspace_uri, api.workspaces["alice"])
    asset["@id"] = asset["dataAddress"]["name"] = asset_id
    FakeEDC.assets[asset_id] = asset
    return asset_id


@pytest.mark.parametrize("owner", ["dataspace", "workspace"])
def test_publish_reports_an_asset_owned_elsewhere(published, owner):
    """B3.4e: before, publish reported ``EDC publish failed`` here, while
    sync and unpublish reported the owner; the asset stays, nothing is
    listed."""
    api = published
    foreign_id = _foreign_offer(api, UNPUBLISHED, owner)
    foreign = copy.deepcopy(FakeEDC.assets[foreign_id])

    result = _publish_response(api, "alice", api.dataspace_uri, [UNPUBLISHED])

    assert result == {
        "requested": [UNPUBLISHED],
        "published": [],
        "failed": {UNPUBLISHED: "owned by another dataspace or workspace"},
    }
    assert FakeEDC.assets[foreign_id] == foreign
    assert _listed(api, "alice", api.dataspace_uri) == {PUBLISHED}


def test_unpublish_reports_why_a_node_was_not_unpublished(published):
    """B3.4c: each URI that was not unpublished has a fixed reason; a URI
    sent twice is tried once."""
    api = published
    foreign = EX + "foreign"
    foreign_id = _foreign_offer(api, foreign)

    response = _unpublish_response(
        api, "alice", api.dataspace_uri, [PUBLISHED, UNPUBLISHED, foreign, PUBLISHED]
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "requested": [PUBLISHED, UNPUBLISHED, foreign, PUBLISHED],
        "unpublished": [PUBLISHED],
        "failed": {
            UNPUBLISHED: "not published",
            foreign: "owned by another dataspace or workspace",
        },
    }
    assert foreign_id in FakeEDC.assets


def test_unpublish_withdraws_an_offer_a_failed_move_left_under_the_old_id(
    published,
):
    """A failed move to the new ids left only the old offer: unpublish
    withdraws it and reports the node unpublished (before: ``not published``
    while the old offer stayed offered)."""
    api = published
    current = edc_asset_id(PUBLISHED, api.dataspace_uri, api.workspaces["alice"])
    del FakeEDC.assets[current]
    del FakeEDC.contracts[contract_definition_id_for(current)]
    old = build_http_asset(
        AbstractAsset(uri=PUBLISHED),
        sindit_api_base_url="http://sindit.invalid:9017",
        dataspace_uri=api.dataspace_uri,
        workspace_uri=api.workspaces["alice"],
    )
    old["@id"] = old["dataAddress"]["name"] = legacy_edc_asset_id(PUBLISHED)
    FakeEDC.assets[old["@id"]] = old
    FakeEDC.contracts[contract_definition_id_for(old["@id"])] = {}

    response = _unpublish_response(api, "alice", api.dataspace_uri, [PUBLISHED])

    assert response.status_code == 200, response.text
    assert response.json()["unpublished"] == [PUBLISHED]
    assert response.json()["failed"] == {}
    assert FakeEDC.assets == {} and FakeEDC.contracts == {}


def test_unpublish_through_a_dataspace_that_does_not_run(published):
    """The node leaves the list; its offer stays until the dataspace runs
    and syncs, and the response says so (B3.4c; before: no reason)."""
    api = published
    api.registry.clear()
    asset_id = edc_asset_id(PUBLISHED, api.dataspace_uri, api.workspaces["alice"])

    response = _unpublish_response(api, "alice", api.dataspace_uri, [PUBLISHED])

    assert response.status_code == 200, response.text
    assert response.json()["unpublished"] == []
    assert response.json()["failed"] == {PUBLISHED: "dataspace not running"}
    assert _listed(api, "alice", api.dataspace_uri) == set()
    assert asset_id in FakeEDC.assets


def _sync_response(api, user, dataspace_uri):
    response = api.client.post(
        "/dataspace/sync", params={"uri": dataspace_uri}, headers=_auth(api, user)
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    "case, reason",
    [
        ("missing", "not found"),
        ("elsewhere", "owned by another dataspace or workspace"),
        ("edc error", "EDC publish failed"),
    ],
)
def test_sync_reports_why_a_listed_node_is_not_offered(
    published, monkeypatch, case, reason
):
    """B3.4c: a listed node that sync could not publish has a fixed reason,
    never the EDC's text."""
    api = published
    asset_id = edc_asset_id(PUBLISHED, api.dataspace_uri, api.workspaces["alice"])
    if case == "missing":
        # Still listed, its triples gone: the real loader raises NodeNotFound.
        graph = api.workspaces["alice"]
        api.kg_service.dataset.update(
            f"DELETE WHERE {{ GRAPH <{graph}> {{ <{PUBLISHED}> ?p ?o }} }}"
        )
    elif case == "elsewhere":
        _foreign_offer(api, PUBLISHED)
    else:
        real_create = FakeEDC.create_asset

        def create_asset(self, payload, may_replace=None):
            if payload["@id"] == asset_id:
                raise EDCManagementClientError("Failed to create asset: HTTP 500")
            return real_create(self, payload, may_replace)

        monkeypatch.setattr(FakeEDC, "create_asset", create_asset)

    result = _sync_response(api, "alice", api.dataspace_uri)

    assert result["failed"] == {PUBLISHED: reason}
    assert result["published"] == 0


@pytest.mark.parametrize("case", ["agreements kept", "EDC unpublish failed"])
def test_sync_reports_why_an_unlisted_offer_stays(published, monkeypatch, case):
    """B3.4c: an offer of a node no longer listed that sync did not delete
    is reported by node URI: kept for an agreement, or the EDC failed."""
    api = published
    offer = build_http_asset(
        AbstractAsset(uri=UNPUBLISHED),
        sindit_api_base_url="http://sindit.invalid:9017",
        dataspace_uri=api.dataspace_uri,
        workspace_uri=api.workspaces["alice"],
    )
    FakeEDC.assets[offer["@id"]] = offer
    if case == "agreements kept":
        FakeEDC.agreed.add(offer["@id"])
    else:
        real = FakeEDC.delete_contract_definition

        def delete_contract_definition(self, cd_id, strict=False):
            if cd_id == contract_definition_id_for(offer["@id"]):
                raise EDCManagementClientError("Failed to delete: HTTP 500")
            return real(self, cd_id, strict)

        monkeypatch.setattr(
            FakeEDC, "delete_contract_definition", delete_contract_definition
        )

    result = _sync_response(api, "alice", api.dataspace_uri)

    assert result["failed"] == {UNPUBLISHED: case}
    assert result["published"] == 1
    assert result["removed"] == 0
    assert offer["@id"] in FakeEDC.assets


def test_publish_to_a_dataspace_that_does_not_run_stores_nothing(fresh):
    api = fresh
    dataspace_uri = EX + "not-running"
    _save_alice_nodes(api)
    _create_dataspace(api, "alice", dataspace_uri, sinditCallbackKeyPath="not/in/vault")

    result = _publish_response(api, "alice", dataspace_uri, [PUBLISHED])

    assert result["published"] == []
    assert result["failed"] == {PUBLISHED: "dataspace not running"}
    assert _listed(api, "alice", dataspace_uri) == set()
    assert FakeEDC.assets == {}


def test_a_publish_that_cannot_be_listed_is_withdrawn(published, monkeypatch):
    """The callback serves listed nodes only: an offer whose node could not
    be added to the list is withdrawn again."""
    api = published
    offers = dict(FakeEDC.assets)
    real = SINDITKGConnector.add_node_values

    def add_node_values(self, node, *args, **kwargs):
        if isinstance(node, DataspaceManagement):
            raise RuntimeError("knowledge graph unavailable")
        return real(self, node, *args, **kwargs)

    monkeypatch.setattr(SINDITKGConnector, "add_node_values", add_node_values)
    response = api.client.post(
        "/dataspace/publish",
        params={"uri": api.dataspace_uri},
        json={"node_uris": [PUBLISHED, UNPUBLISHED]},
        headers=_auth(api, "alice"),
    )
    monkeypatch.undo()

    assert response.status_code == 500
    assert FakeEDC.assets == offers
    assert _listed(api, "alice", api.dataspace_uri) == {PUBLISHED}


@pytest.mark.parametrize(
    "route",
    [
        "publish_nodes_to_dataspace",
        "unpublish_nodes_from_dataspace",
        "sync_dataspace",
        "test_dataspace_connection",
        "delete_dataspace_management",
        "create_dataspace_management",
    ],
)
def test_dataspace_writes_run_after_other_writes_in_the_workspace(fresh, route):
    """Publish and delete hold the workspace's write lock, as DELETE /kg/node
    does: a node deleted while it is published is not listed. Creating holds
    it too, so no other request stores the URI between its check and its
    write (X-01). Unpublish, sync and the connection test (which writes
    ``isActive``) too (B6.8)."""
    endpoint = getattr(fresh.ds_endpoints, route)
    assert getattr(endpoint, "one_write_per_workspace", False)


def _held_write_lock(user_workspace):
    """Hold the write lock of ``user_workspace`` as another write would."""
    from sindit.api.workspace_writes import workspace_write_lock

    lock = workspace_write_lock(user_workspace)
    asyncio.run(lock.acquire())
    return lock


_DATASPACE_WRITES = {
    "publish": ("POST", "/dataspace/publish", {"node_uris": [PUBLISHED]}),
    "unpublish": ("DELETE", "/dataspace/publish", {"node_uris": [PUBLISHED]}),
    "sync": ("POST", "/dataspace/sync", None),
    "test_connection": ("POST", "/dataspace/test_connection", None),
}


@pytest.mark.parametrize("route", sorted(_DATASPACE_WRITES))
def test_a_dataspace_write_waits_for_another_write_of_its_workspace(
    published, route, monkeypatch
):
    """B6.8: before, unpublish, sync and the connection test ran while
    another write of the workspace (a node delete, say) was under way, and
    all four loaded the workspace's dataspaces before taking the lock
    (loading can start a connector, which writes its status and syncs its
    offers)."""
    api = published
    method, path, body = _DATASPACE_WRITES[route]
    loads = []
    real_load = api.ds_endpoints.load_dataspaces_for_current_graph

    def load(**kwargs):
        loads.append(kwargs)
        return real_load(**kwargs)

    monkeypatch.setattr(api.ds_endpoints, "load_dataspaces_for_current_graph", load)
    lock = _held_write_lock(api.workspaces["alice"])
    responses = []

    def write():
        responses.append(
            api.client.request(
                method,
                path,
                params={"uri": api.dataspace_uri},
                json=body,
                headers=_auth(api, "alice"),
            )
        )

    thread = threading.Thread(target=write)
    try:
        thread.start()
        deadline = time.monotonic() + 10
        while not lock._waiters:
            assert not responses, "the request did not wait for the lock"
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert not responses
        assert not loads, "the dataspaces were loaded before the lock"
    finally:
        lock.release()
        thread.join(timeout=10)

    assert len(responses) == 1
    assert loads
    assert responses[0].status_code == 200, responses[0].text


@pytest.mark.parametrize("route", sorted(_DATASPACE_WRITES))
def test_a_dataspace_write_does_not_wait_for_another_workspace(published, route):
    api = published
    method, path, body = _DATASPACE_WRITES[route]
    lock = _held_write_lock(api.workspaces["bob"])
    responses = []

    def write():
        responses.append(
            api.client.request(
                method,
                path,
                params={"uri": api.dataspace_uri},
                json=body,
                headers=_auth(api, "alice"),
            )
        )

    thread = threading.Thread(target=write)
    try:
        thread.start()
        thread.join(timeout=10)
        assert responses, "the request waited for another workspace's write"
    finally:
        lock.release()
        thread.join(timeout=10)

    assert responses[0].status_code == 200, responses[0].text


def test_a_dataspace_delete_waits_for_a_node_delete(published, monkeypatch):
    """Before: the dataspace delete could stop the connector while a node
    delete had removed the node from the list but not yet unpublished it, so
    neither withdrew its offer."""
    api = published
    kg_endpoints = sys.modules["sindit.api.kg_endpoints"]
    entered, release = threading.Event(), threading.Event()
    real = kg_endpoints.unpublish_node_from_dataspaces

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(kg_endpoints, "unpublish_node_from_dataspaces", paused)
    responses = {}

    def delete(name, path, params):
        responses[name] = api.client.delete(
            path, params=params, headers=_auth(api, "alice")
        )

    node = threading.Thread(
        target=delete, args=("node", "/kg/node", {"node_uri": PUBLISHED})
    )
    dataspace = threading.Thread(
        target=delete,
        args=("dataspace", "/dataspace/management", {"uri": api.dataspace_uri}),
    )
    try:
        node.start()
        assert entered.wait(10)
        dataspace.start()
        dataspace.join(timeout=0.3)
        assert dataspace.is_alive()  # waits for the node delete
        release.set()
        node.join(timeout=10)
        dataspace.join(timeout=10)
    finally:
        release.set()

    assert responses["node"].status_code == 200, responses["node"].text
    assert responses["dataspace"].status_code == 200, responses["dataspace"].text
    assert FakeEDC.assets == {}
    assert FakeEDC.contracts == {}


def test_a_dataspace_without_its_callback_key_is_still_cleaned_up(published):
    """Withdrawing needs the management key only: a dataspace that does not
    run because its callback key is gone from the vault still has its offers
    withdrawn."""
    api = published
    api.registry.clear()
    vault = api.user_vault("alice")
    vault.deleteSecret(CALLBACK_KEY_PATH)
    try:
        _delete_dataspace(api, "alice", api.dataspace_uri)
    finally:
        vault.storeSecret(CALLBACK_KEY_PATH, api.callback_keys["alice"])

    assert FakeEDC.assets == {}
    assert FakeEDC.contracts == {}


def test_a_failed_node_delete_brings_the_dataspace_back(published, monkeypatch):
    """If the node cannot be deleted after its offers were withdrawn, the
    next request starts the dataspace again, which publishes them again."""
    api = published
    offers = dict(FakeEDC.assets)

    def refused(self, node_uri):
        raise RuntimeError("knowledge graph unavailable")

    monkeypatch.setattr(SINDITKGConnector, "delete_node", refused)
    response = api.client.delete(
        "/dataspace/management",
        params={"uri": api.dataspace_uri},
        headers=_auth(api, "alice"),
    )
    monkeypatch.undo()
    assert response.status_code == 500
    assert FakeEDC.assets == {}

    api.client.get("/dataspace", headers=_auth(api, "alice"))

    assert f"{api.workspaces['alice']}::{api.dataspace_uri}" in api.registry
    assert FakeEDC.assets.keys() == offers.keys()


@pytest.mark.parametrize("listed", [False, True])
def test_a_publish_that_fails_at_its_contract_is_withdrawn(
    published, monkeypatch, listed
):
    """The asset is created before its contract definition: if that fails,
    the asset of a node not listed is withdrawn; the offer of a listed node
    stays."""
    api = published
    node_uri = PUBLISHED if listed else UNPUBLISHED
    asset_id = edc_asset_id(node_uri, api.dataspace_uri, api.workspaces["alice"])
    offers = dict(FakeEDC.assets)

    def refused(self, payload):
        raise EDCManagementClientError("Failed to create contract definition")

    monkeypatch.setattr(FakeEDC, "create_contract_definition", refused)

    result = _publish_response(api, "alice", api.dataspace_uri, [node_uri])

    assert result["failed"] == {node_uri: "EDC publish failed"}
    assert (asset_id in FakeEDC.assets) == listed
    assert FakeEDC.assets.keys() == offers.keys()
    assert _listed(api, "alice", api.dataspace_uri) == {PUBLISHED}


def test_publish_through_a_rebuilt_connector_keeps_its_status(published):
    """Before: the list was saved on the node read before the connector was
    started, which put back the status the start had replaced."""
    api = published
    kg = _in_graph(api, api.workspaces["alice"])
    node = kg.get_dataspace_node_by_uri(api.dataspace_uri)
    node.isActive = False
    kg.save_node(node)
    api.registry.clear()

    _publish_response(api, "alice", api.dataspace_uri, [UNPUBLISHED])

    stored = _stored_dataspace(api, "alice", api.dataspace_uri)
    assert stored.isActive is True
    assert _listed(api, "alice", api.dataspace_uri) == {PUBLISHED, UNPUBLISHED}


def test_marking_a_dataspace_inactive_keeps_its_published_list(published, monkeypatch):
    """BE-23: before, the node it had read was saved back whole, so a node
    published after that read was dropped from the list."""
    api = published
    kg = _in_graph(api, api.workspaces["alice"])
    stale = kg.get_dataspace_node_by_uri(api.dataspace_uri)
    _publish_response(api, "alice", api.dataspace_uri, [UNPUBLISHED])
    monkeypatch.setattr(
        SINDITKGConnector, "get_dataspace_node_by_uri", lambda *a, **k: stale
    )

    api.setup_dataspace._mark_inactive(api.dataspace_uri, kg)
    monkeypatch.undo()

    assert _stored_dataspace(api, "alice", api.dataspace_uri).isActive is False
    assert _listed(api, "alice", api.dataspace_uri) == {PUBLISHED, UNPUBLISHED}


def test_an_unpublish_keeps_a_member_removed_meanwhile_out(published, monkeypatch):
    """BE-23: before, the list it had read, minus the node unpublished, was
    saved back, so a member removed after that read (its node deleted) came
    back."""
    api = published
    kg = _in_graph(api, api.workspaces["alice"])
    _publish_response(api, "alice", api.dataspace_uri, [UNPUBLISHED])
    stale = kg.get_dataspace_node_by_uri(api.dataspace_uri)
    kg.delete_node(UNPUBLISHED)
    monkeypatch.setattr(
        SINDITKGConnector, "get_dataspace_node_by_uri", lambda *a, **k: stale
    )

    response = api.client.request(
        "DELETE",
        "/dataspace/publish",
        params={"uri": api.dataspace_uri},
        json={"node_uris": [PUBLISHED]},
        headers=_auth(api, "alice"),
    )
    monkeypatch.undo()

    assert response.status_code == 200
    assert _listed(api, "alice", api.dataspace_uri) == set()


def test_a_list_saved_despite_an_error_keeps_its_offers(published, monkeypatch):
    """A save that is stored and then raises (a timeout after the commit,
    say) is read back: the node is listed, so its offer stays."""
    api = published
    real = SINDITKGConnector.add_node_values

    def saved_then_raised(self, node, *args, **kwargs):
        result = real(self, node, *args, **kwargs)
        if isinstance(node, DataspaceManagement):
            raise RuntimeError("read timed out")
        return result

    monkeypatch.setattr(SINDITKGConnector, "add_node_values", saved_then_raised)

    result = _publish_response(api, "alice", api.dataspace_uri, [UNPUBLISHED])

    assert result["published"] == [UNPUBLISHED]
    asset_id = edc_asset_id(UNPUBLISHED, api.dataspace_uri, api.workspaces["alice"])
    assert asset_id in FakeEDC.assets
    assert _listed(api, "alice", api.dataspace_uri) == {PUBLISHED, UNPUBLISHED}


def test_a_list_of_unknown_state_is_synced_again(published, monkeypatch):
    """If the list cannot be read back after a failed save, the dataspace
    is synced again by the next request of the workspace."""
    api = published
    failing = []
    real_get = SINDITKGConnector.get_dataspace_node_by_uri

    def add_node_values(self, node, *args, **kwargs):
        failing.append(True)
        raise RuntimeError("knowledge graph unavailable")

    def get_dataspace_node_by_uri(self, *args, **kwargs):
        if failing:
            raise RuntimeError("knowledge graph unavailable")
        return real_get(self, *args, **kwargs)

    monkeypatch.setattr(SINDITKGConnector, "add_node_values", add_node_values)
    monkeypatch.setattr(
        SINDITKGConnector, "get_dataspace_node_by_uri", get_dataspace_node_by_uri
    )
    response = api.client.post(
        "/dataspace/publish",
        params={"uri": api.dataspace_uri},
        json={"node_uris": [UNPUBLISHED]},
        headers=_auth(api, "alice"),
    )
    monkeypatch.undo()

    assert response.status_code == 500
    key = f"{api.workspaces['alice']}::{api.dataspace_uri}"
    assert key in api.setup_dataspace._incomplete
    assert api.workspaces["alice"] not in api.loaded

    api.client.get("/dataspace", headers=_auth(api, "alice"))

    # Synced from the stored list: the offer of the unlisted node is gone.
    assert set(FakeEDC.assets) == {
        edc_asset_id(PUBLISHED, api.dataspace_uri, api.workspaces["alice"])
    }
    assert key not in api.setup_dataspace._incomplete


def test_publish_reports_a_node_that_cannot_be_published(published):
    """A stored node of a class the node model does not load (here another
    dataspace) is not reported as missing."""
    api = published
    other = EX + "other-dataspace"
    _create_dataspace(api, "alice", other)

    result = _publish_response(api, "alice", api.dataspace_uri, [other])

    assert result["failed"] == {other: "not publishable"}


def test_a_load_that_ends_after_a_failed_delete_leaves_it_to_be_restored(
    published, monkeypatch
):
    """A load that checked the dataspace before a failed delete took it down
    and ends after it does not mark the workspace as loaded: the next
    request still starts the dataspace again."""
    api = published
    other = EX + "slow-dataspace"
    slow_edc = "http://edc-slow.invalid/management"
    _store_published_dataspace(api, other, endpoint=slow_edc)
    api.loaded.clear()
    entered, release = _block_health_check(monkeypatch, slow_edc)
    load = threading.Thread(
        target=api.client.get,
        args=("/dataspace",),
        kwargs={"headers": _auth(api, "alice")},
    )

    def refused(self, node_uri):
        raise RuntimeError("knowledge graph unavailable")

    try:
        load.start()
        assert entered.wait(10)  # checked the published dataspace already
        with monkeypatch.context() as m:
            m.setattr(SINDITKGConnector, "delete_node", refused)
            response = api.client.delete(
                "/dataspace/management",
                params={"uri": api.dataspace_uri},
                headers=_auth(api, "alice"),
            )
        assert response.status_code == 500
        release.set()
        load.join(timeout=10)
    finally:
        release.set()
    assert api.workspaces["alice"] not in api.loaded

    api.client.get("/dataspace", headers=_auth(api, "alice"))

    assert f"{api.workspaces['alice']}::{api.dataspace_uri}" in api.registry
    asset_id = edc_asset_id(PUBLISHED, api.dataspace_uri, api.workspaces["alice"])
    assert asset_id in FakeEDC.assets


def test_a_failed_reload_before_publishing_creates_no_offer(published, monkeypatch):
    """The dataspace is read again after its connector is started and before
    anything is published: if that read fails, nothing is offered."""
    api = published
    offers = dict(FakeEDC.assets)
    ready = []
    real_nodes = api.ds_endpoints._nodes_to_publish
    real_get = SINDITKGConnector.get_dataspace_node_by_uri

    def nodes_to_publish(*args, **kwargs):
        result = real_nodes(*args, **kwargs)
        ready.append(True)
        return result

    def get_dataspace_node_by_uri(self, *args, **kwargs):
        if ready:
            raise RuntimeError("read timed out")
        return real_get(self, *args, **kwargs)

    monkeypatch.setattr(api.ds_endpoints, "_nodes_to_publish", nodes_to_publish)
    monkeypatch.setattr(
        SINDITKGConnector, "get_dataspace_node_by_uri", get_dataspace_node_by_uri
    )
    response = api.client.post(
        "/dataspace/publish",
        params={"uri": api.dataspace_uri},
        json={"node_uris": [UNPUBLISHED]},
        headers=_auth(api, "alice"),
    )
    monkeypatch.undo()

    assert response.status_code == 500
    assert FakeEDC.assets == offers
    assert _listed(api, "alice", api.dataspace_uri) == {PUBLISHED}


def test_a_delete_stored_despite_an_error_stops_waiting(published, monkeypatch):
    """A delete that is stored and then raises leaves the dataspace waiting
    to be started again; the next load finds it gone, so it stops waiting
    and the workspace counts as loaded again (before: every request read
    the workspace's dataspaces again)."""
    api = published
    real = SINDITKGConnector.delete_node

    def deleted_then_raised(self, node_uri):
        real(self, node_uri)
        raise RuntimeError("read timed out")

    monkeypatch.setattr(SINDITKGConnector, "delete_node", deleted_then_raised)
    response = api.client.delete(
        "/dataspace/management",
        params={"uri": api.dataspace_uri},
        headers=_auth(api, "alice"),
    )
    monkeypatch.undo()
    assert response.status_code == 500
    assert api.workspaces["alice"] not in api.loaded

    api.client.get("/dataspace", headers=_auth(api, "alice"))

    assert api.workspaces["alice"] in api.loaded
    assert not api.setup_dataspace.dataspace_ownership_unknown(api.dataspace_uri)
    assert not any(k.endswith(f"::{api.dataspace_uri}") for k in api.registry)
    assert FakeEDC.assets == {}


def test_creating_a_stored_dataspace_uri_is_refused_and_changes_nothing(fresh):
    """X-01 (B3.6, decision 3): a dataspace created under the URI of a stored
    one got the new settings and a restarted connector. Now: 409, the stored
    node and its running connector stay."""
    api = fresh
    dataspace_uri = EX + "taken"
    _create_dataspace(api, "alice", dataspace_uri, label="first")
    key = f"{api.workspaces['alice']}::{dataspace_uri}"
    running = api.registry[key]
    kg = _in_graph(api, api.workspaces["alice"])
    graph = api.kg_service.dataset.graph(URIRef(api.workspaces["alice"]))
    before = set(graph.triples((URIRef(dataspace_uri), None, None)))

    response = api.client.post(
        "/dataspace/management",
        json=_dataspace_body(
            dataspace_uri, label="second", endpoint="http://other.invalid/m"
        ),
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 409, response.text
    assert dataspace_uri in response.json()["detail"]
    assert set(graph.triples((URIRef(dataspace_uri), None, None))) == before
    assert str(kg.get_dataspace_node_by_uri(dataspace_uri).label) == "first"
    assert api.registry[key] is running


def test_a_refused_dataspace_create_starts_nothing(fresh):
    """Round 1, finding 2: a stored dataspace whose connector does not run
    (its workspace not loaded yet). The refused create neither starts nor
    syncs it."""
    api = fresh
    dataspace_uri = EX + "stored-not-running"
    _in_graph(api, api.workspaces["alice"]).save_node(
        DataspaceManagement(
            **_dataspace_body(dataspace_uri, sinditWorkspaceUri=api.workspaces["alice"])
        )
    )

    response = api.client.post(
        "/dataspace/management",
        json=_dataspace_body(dataspace_uri),
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 409, response.text
    assert api.registry == {}
    assert FakeEDC.keys == [] and FakeEDC.health_checks == []
    assert api.workspaces["alice"] not in api.loaded


def test_a_dataspace_create_with_overwrite_replaces_it(fresh):
    """``overwrite=true`` saves the new settings and restarts the connector,
    as every save did before."""
    api = fresh
    dataspace_uri = EX + "replaced"
    _create_dataspace(api, "alice", dataspace_uri, label="first")
    key = f"{api.workspaces['alice']}::{dataspace_uri}"
    running = api.registry[key]

    _create_dataspace(api, "alice", dataspace_uri, overwrite=True, label="second")

    kg = _in_graph(api, api.workspaces["alice"])
    assert str(kg.get_dataspace_node_by_uri(dataspace_uri).label) == "second"
    assert api.registry[key] is not running


def test_a_dataspace_uri_stored_as_another_node_is_refused(fresh):
    """The URI of a stored node of another class is taken as well."""
    api = fresh
    node_uri = EX + "an-asset"
    _in_graph(api, api.workspaces["alice"]).save_node(
        AbstractAsset(uri=node_uri, label="asset")
    )

    response = api.client.post(
        "/dataspace/management",
        json=_dataspace_body(node_uri),
        headers=_auth(api, "alice"),
    )

    assert response.status_code == 409, response.text


def test_dataspace_list_limit_is_bounded(fresh, monkeypatch):
    """``GET /dataspace`` takes ``limit`` up to 1000; a larger one is refused
    with 422, not capped, before the workspace's dataspaces are loaded (B6.7,
    decision 36; the other lists in test_list_limit.py)."""
    from sindit.api.paging import MAX_LIMIT

    api = fresh
    loads = []
    load = api.ds_endpoints.load_dataspaces_for_current_graph

    def recording_load(*args, **kwargs):
        loads.append(kwargs.get("username"))
        return load(*args, **kwargs)

    monkeypatch.setattr(
        api.ds_endpoints, "load_dataspaces_for_current_graph", recording_load
    )

    above = api.client.get(
        "/dataspace", params={"limit": MAX_LIMIT + 1}, headers=_auth(api, "alice")
    )
    assert above.status_code == 422
    [error] = above.json()["detail"]
    assert error["loc"] == ["query", "limit"]
    assert error["type"] == "less_than_equal"
    assert loads == []
    assert not api.loaded

    at_bound = api.client.get(
        "/dataspace", params={"limit": MAX_LIMIT}, headers=_auth(api, "alice")
    )
    assert at_bound.status_code == 200
    assert at_bound.json() == []
    assert loads == ["alice"]


# ------------------------------------------------------------------- B8.3

# The classes the frontend's publish dialog offers (FE-35), by local name.
FRONTEND_PUBLISHABLE = {
    "AbstractAsset",
    "AbstractAssetProperty",
    "DatabaseProperty",
    "StreamingProperty",
    "TimeseriesProperty",
    "S3ObjectProperty",
    "PropertyCollection",
    "File",
    "AIInferenceProperty",
}
CONNECTION = EX + "connection"


def test_the_publishable_classes_are_the_frontends():
    """Of the classes nodes load as, exactly the frontend's list is
    publishable (one list in the backend, subclasses included)."""
    publishable = {
        str(class_uri).rsplit("#", 1)[-1]
        for class_uri, cls in NodeURIClassMapping.items()
        if issubclass(cls, connector_dataspace.PUBLISHABLE_CLASSES)
    }

    assert publishable == FRONTEND_PUBLISHABLE


def test_publish_offers_no_connection_or_dataspace(published):
    """Before: a Connection (its settings name credentials) was published
    like an asset; any loadable class was."""
    api = published
    _in_graph(api, api.workspaces["alice"]).save_node(
        Connection(uri=CONNECTION, type="mqtt", host="broker.invalid")
    )
    other = EX + "other-dataspace"
    _create_dataspace(api, "alice", other)
    offers = dict(FakeEDC.assets)

    result = _publish_response(api, "alice", api.dataspace_uri, [CONNECTION, other])

    assert result == {
        "requested": [CONNECTION, other],
        "published": [],
        "failed": {CONNECTION: "not publishable", other: "not publishable"},
    }
    assert FakeEDC.assets == offers
    assert _listed(api, "alice", api.dataspace_uri) == {PUBLISHED}


@pytest.mark.parametrize(
    "cls",
    [
        AbstractAsset,
        AbstractAssetProperty,
        DatabaseProperty,
        StreamingProperty,
        TimeseriesProperty,
        S3ObjectProperty,
        File,
        PropertyCollection,
        AIInferenceProperty,
    ],
    ids=lambda cls: cls.__name__,
)
def test_each_publishable_class_is_published_and_served(published, cls):
    api = published
    node_uri = EX + "node-" + cls.__name__
    _in_graph(api, api.workspaces["alice"]).save_node(cls(uri=node_uri, label="n"))

    result = _publish_response(api, "alice", api.dataspace_uri, [node_uri])

    assert result["published"] == [node_uri]
    assert result["failed"] == {}
    asset_id = edc_asset_id(node_uri, api.dataspace_uri, api.workspaces["alice"])
    assert asset_id in FakeEDC.assets
    served = _callback(api, api.dataspace_uri, node_uri, api.callback_keys["alice"])
    assert served.status_code == 200


def _offer_from_before(api, node_uri, legacy=False):
    """An offer of ``node_uri`` by Alice's dataspace, under its current id or
    its id before decision 4."""
    offer = build_http_asset(
        types.SimpleNamespace(uri=node_uri),
        sindit_api_base_url="http://sindit.invalid:9017",
        dataspace_uri=api.dataspace_uri,
        workspace_uri=api.workspaces["alice"],
    )
    if legacy:
        offer["@id"] = offer["dataAddress"]["name"] = legacy_edc_asset_id(node_uri)
    FakeEDC.assets[offer["@id"]] = offer
    contract_id = contract_definition_id_for(offer["@id"])
    FakeEDC.contracts[contract_id] = {"@id": contract_id}
    return offer["@id"]


def _list_from_before(api, node_uri):
    """``node_uri`` on Alice's published list, as a publish before B8.3
    left it."""
    _in_graph(api, api.workspaces["alice"]).add_node_values(
        DataspaceManagement(
            uri=api.dataspace_uri, dataspaceAssets=[URIRefNode(uri=node_uri)]
        ),
        ["dataspaceAssets"],
    )


def _list_connection_from_before(api):
    """CONNECTION listed on Alice's dataspace and offered."""
    _in_graph(api, api.workspaces["alice"]).save_node(
        Connection(uri=CONNECTION, type="mqtt", host="broker.invalid")
    )
    _list_from_before(api, CONNECTION)
    return _offer_from_before(api, CONNECTION)


@pytest.mark.parametrize(
    "case, reason, removed",
    [
        ("current id", "not publishable", 1),
        ("both ids", "not publishable", 2),
        ("old id agreed", "not publishable", 1),
        ("current id fails", "EDC unpublish failed", 1),
    ],
)
def test_sync_withdraws_a_listed_node_of_another_class(
    published, monkeypatch, case, reason, removed
):
    """Before: sync published every listed node again, a Connection too.
    Each id's deleted asset counts in ``removed``."""
    api = published
    asset_id = _list_connection_from_before(api)
    if case != "current id":
        old_id = _offer_from_before(api, CONNECTION, legacy=True)
    if case == "old id agreed":
        FakeEDC.agreed.add(old_id)
    if case == "current id fails":
        real = FakeEDC.delete_contract_definition

        def delete_contract_definition(self, cd_id, strict=False):
            if cd_id == contract_definition_id_for(asset_id):
                raise EDCManagementClientError("Failed to delete: HTTP 500")
            return real(self, cd_id, strict)

        monkeypatch.setattr(
            FakeEDC, "delete_contract_definition", delete_contract_definition
        )

    result = _sync_response(api, "alice", api.dataspace_uri)

    assert result["failed"] == {CONNECTION: reason}
    assert result["removed"] == removed
    assert result["published"] == 1
    connector = api.registry[f"{api.workspaces['alice']}::{api.dataspace_uri}"]
    if case == "current id fails":
        assert asset_id in FakeEDC.assets
        assert connector.last_sync_complete is False
    else:
        assert asset_id not in FakeEDC.assets
        assert contract_definition_id_for(asset_id) not in FakeEDC.contracts
    if case == "old id agreed":
        assert old_id in FakeEDC.assets
        assert contract_definition_id_for(old_id) not in FakeEDC.contracts
    # It stays listed: the owner removes it with an unpublish.
    assert _listed(api, "alice", api.dataspace_uri) == {PUBLISHED, CONNECTION}


def test_sync_withdraws_a_listed_node_of_a_class_it_cannot_load(published):
    """A listed node stored with a class the node model does not load (here
    another dataspace) is withdrawn as not publishable, not reported as
    missing or as a failed publish."""
    api = published
    other = EX + "other-dataspace"
    _create_dataspace(api, "alice", other)
    _list_from_before(api, other)
    asset_id = _offer_from_before(api, other)

    result = _sync_response(api, "alice", api.dataspace_uri)

    assert result["failed"] == {other: "not publishable"}
    assert result["removed"] == 1
    assert asset_id not in FakeEDC.assets
    assert _listed(api, "alice", api.dataspace_uri) == {PUBLISHED, other}
    connector = api.registry[f"{api.workspaces['alice']}::{api.dataspace_uri}"]
    assert connector.last_sync_complete is True


def test_callback_refuses_a_listed_node_of_another_class(published):
    """Before: a Connection listed from before was served to the EDC data
    plane (also through an asset kept for a contract agreement)."""
    api = published
    _list_connection_from_before(api)

    response = _callback(api, api.dataspace_uri, CONNECTION, api.callback_keys["alice"])

    assert response.status_code == 404


def test_a_dataspace_connector_publishes_no_other_class(published):
    api = published
    connector = api.registry[f"{api.workspaces['alice']}::{api.dataspace_uri}"]
    offers = dict(FakeEDC.assets)

    with pytest.raises(connector_dataspace.NotPublishable):
        connector.publish_node(Connection(uri=CONNECTION))

    assert FakeEDC.assets == offers
