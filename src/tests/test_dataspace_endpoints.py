"""Dataspace routes: server-side workspace, published-only callback (BE-04,
BE-05, BE-27).

Before this fix:
- ``POST /dataspace/management`` kept a client-chosen ``sinditWorkspaceUri``,
  so a user could bind their dataspace (and its callback) to another user's
  workspace graph;
- the callback ``GET /dataspace/node`` served any node of that workspace at a
  caller-chosen depth, published or not, and switched the shared graph;
- ``GET /dataspace/catalog`` returned the callback key (``authCode``).

The routes are tested over HTTP without GraphDB, as in test_metamodel_auth.py:
the API modules are imported against a stand-in
``sindit.initialize_kg_connectors`` whose ``SINDITKGConnector`` runs its SPARQL
on an in-memory rdflib dataset (named graphs included). The EDC Management API
is replaced by an in-memory fake. Authentication is the real in-memory service
with temporary user, workspace and vault files.
"""

import importlib
import json
import logging
import secrets
import sys
import types
from pathlib import Path

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from passlib.context import CryptContext
from rdflib import Dataset

import sindit.dataspace.connector_dataspace as connector_dataspace
import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.dataspace.edc_client import EDCManagementClient, EDCManagementClientError
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.knowledge_graph.dataspace_model import DataspaceManagement
from sindit.knowledge_graph.graph_model import AbstractAsset, AbstractAssetProperty
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

PASSWORD = "only-for-this-test"
USERS = ("alice", "bob")
CALLBACK_KEY_PATH = "dataspace/callback-key"
EX = "http://example.org/test#"
PUBLISHED, UNPUBLISHED, CHILD = EX + "published", EX + "unpublished", EX + "child"
SHARED = EX + "shared"

# Modules imported fresh here, and restored afterwards.
_FRESH = (
    "sindit.api.api",
    "sindit.api.authentication_endpoints",
    "sindit.api.dataspace_endpoints",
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
    """In-memory EDC Management API shared by every connector."""

    assets: dict = {}

    def __init__(self, endpoint=None, auth_type=None, auth_key=None, **_):
        pass

    def health_check(self):
        return True

    def create_policy_definition(self, payload):
        return payload["@id"]

    def list_assets(self, query=None):
        return [json.loads(json.dumps(a)) for a in FakeEDC.assets.values()]

    def create_asset(self, payload):
        FakeEDC.assets[payload["@id"]] = payload
        return payload["@id"]

    def create_contract_definition(self, payload):
        return payload["@id"]

    def delete_contract_definition(self, cd_id):
        return True

    def delete_asset(self, asset_id):
        return FakeEDC.assets.pop(asset_id, None) is not None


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
        # Query files are read relative to the package directory.
        mp.chdir(Path(kg_connector_module.__file__).parents[1])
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
            import sindit.dataspace.setup_dataspace as setup_dataspace
            from sindit.initialize_authentication import workspaceService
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
                client=client,
                kg=stand_in.sindit_kg_connector,
                kg_service=stand_in.sindit_kg_connector._SINDITKGConnector__kg_service,
                registry=setup_dataspace.dataspace_connectors,
                loaded=setup_dataspace._initialized_workspaces,
                tokens=tokens,
                workspaces=workspaces,
                callback_keys=callback_keys,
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
        api.registry.clear()
        api.loaded.clear()
        FakeEDC.assets.clear()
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


def _create_dataspace(api, user, uri, **extra):
    response = api.client.post(
        "/dataspace/management",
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


def _shared_graph_moves_to_bob_after_login(api):
    """Simulate Bob's request switching the shared graph between Alice's
    login dependency and her route handler."""
    real = api.ds_endpoints._load_dataspaces

    def switched(
        current_user=Depends(api.auth_endpoints.get_current_active_user),
    ):
        workspace = real(current_user)
        api.kg.set_graph_uri(api.workspaces["bob"])
        return workspace

    api.app.dependency_overrides[real] = switched


def test_management_writes_the_callers_graph_whatever_the_shared_graph(fresh):
    api = fresh
    dataspace_uri = EX + "same-uri"
    bob_kg = _in_graph(api, api.workspaces["bob"])
    bob_kg.save_node(
        DataspaceManagement(
            **_dataspace_body(dataspace_uri, dataspaceDescription="bob's")
        )
    )
    _shared_graph_moves_to_bob_after_login(api)

    _create_dataspace(api, "alice", dataspace_uri, dataspaceDescription="alice's")

    bob_node = bob_kg.get_dataspace_node_by_uri(dataspace_uri)
    assert str(bob_node.dataspaceDescription) == "bob's"
    alice_node = _in_graph(api, api.workspaces["alice"]).get_dataspace_node_by_uri(
        dataspace_uri
    )
    assert str(alice_node.dataspaceDescription) == "alice's"
    _assert_bound_to_alice(api, dataspace_uri)


def test_loading_reads_the_given_workspace_whatever_the_shared_graph(fresh):
    api = fresh
    for user in USERS:
        _in_graph(api, api.workspaces[user]).save_node(
            DataspaceManagement(**_dataspace_body(EX + f"{user}-dataspace"))
        )
    api.kg.set_graph_uri(api.workspaces["bob"])

    api.setup_dataspace.load_dataspaces_for_current_graph(
        force=True, username="alice", workspace_uri=api.workspaces["alice"]
    )

    assert list(api.registry) == [f"{api.workspaces['alice']}::{EX}alice-dataspace"]
    connector = api.registry[f"{api.workspaces['alice']}::{EX}alice-dataspace"]
    # Its sync and status writes go to Alice's graph too.
    assert connector.kg_connector.get_graph_uri() == api.workspaces["alice"]
    assert api.kg.get_graph_uri() == api.workspaces["bob"]


# ------------------------------------------------------------------- BE-05


def test_callback_serves_a_published_node(published):
    api = published
    response = _callback(api, api.dataspace_uri, PUBLISHED, api.callback_keys["alice"])
    assert response.status_code == 200, response.text
    assert response.json()["uri"] == PUBLISHED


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
    leaves the graph of the last user request alone."""
    api = published
    api.kg.set_graph_uri(api.workspaces["bob"])
    response = _callback(api, api.dataspace_uri, PUBLISHED, api.callback_keys["alice"])
    assert response.status_code == 200, response.text
    assert api.kg.get_graph_uri() == api.workspaces["bob"]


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


def _publish_same_uri_from_both_workspaces(api, last):
    """Alice and Bob each list SHARED in their own dataspace. The EDC holds
    one asset for it (ids derive from the node URI), owned by whoever
    published last."""
    for user in USERS:
        _in_graph(api, api.workspaces[user]).save_node(
            AbstractAsset(uri=SHARED, label=f"{user}'s")
        )
        _create_dataspace(api, user, EX + f"{user}-dataspace")
    first = [u for u in USERS if u != last][0]
    for user in (first, last):
        _publish(api, user, EX + f"{user}-dataspace", [SHARED])
    (asset,) = FakeEDC.assets.values()
    return asset["@id"]


def _delete_dataspace(api, user):
    response = api.client.delete(
        "/dataspace/management",
        params={"uri": EX + f"{user}-dataspace"},
        headers=_auth(api, user),
    )
    assert response.status_code == 200, response.text


def test_delete_leaves_another_workspaces_offer_for_the_same_uri(fresh):
    api = fresh
    asset_id = _publish_same_uri_from_both_workspaces(api, last="bob")
    _delete_dataspace(api, "alice")
    assert asset_id in FakeEDC.assets


def test_delete_removes_its_own_offers(fresh):
    api = fresh
    asset_id = _publish_same_uri_from_both_workspaces(api, last="alice")
    _delete_dataspace(api, "alice")
    assert asset_id not in FakeEDC.assets
