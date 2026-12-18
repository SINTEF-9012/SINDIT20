"""Delete a workspace (B10.1, decisions 49 and 50).

There was no way to remove a workspace: ``/ws/get``, ``/ws/list`` and
``/ws/switch`` only, so test and misnamed workspaces piled up. Now
``DELETE /ws/workspace`` with ``{"workspace": <name or URI>}`` stops the
workspace's connections, properties and AI invokers, takes down its
dataspaces (offers withdrawn, agreements kept), drops its graph and removes it
from the registry; ``DefaultWorkspace`` is never deleted (409), and deleting
the current workspace makes ``DefaultWorkspace`` current, created if missing.
A start, refresh or startup loading under way installs nothing of a workspace
being deleted, and a write that waited for the workspace's lock answers 403.

Service tests use a temporary registry file. Route tests use the API modules,
the in-memory knowledge graph and the two accounts of
test_workspace_isolation.py; the EDC is the fake of
test_dataspace_endpoints.py.
"""

import asyncio
import copy
import logging
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest
from rdflib import URIRef

import sindit.dataspace.connector_dataspace as connector_dataspace
import tests.test_workspace_isolation as isolation
from sindit.authentication.models import User
from sindit.authentication.workspace_service import (
    DefaultWorkspaceKept,
    WorkspaceGraphShared,
    WorkspaceService,
    graph_name_owners,
)
from fastapi import HTTPException

from sindit.api import workspace_writes
from sindit.authentication import workspace_service as workspace_module
from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
    GraphDBQueryError,
    GraphDBTimeoutError,
)
from sindit.connectors.connector_s3 import S3Connector
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.dataspace.edc_mapping import contract_definition_id_for, edc_asset_id
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.knowledge_graph.dataspace_model import DataspaceManagement
from sindit.knowledge_graph.graph_model import KG_NS, AbstractAsset, Connection
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util import runtime_registry
from sindit.util.log import account_ref
from sindit.util.private_file import NotDurableError
from tests.test_dataspace_endpoints import FakeEDC

api = isolation.api

EX = isolation.EX
CONNECTION, PROPERTY = isolation.CONNECTION, isolation.PROPERTY
DEPLOYMENT, PREDICTION = isolation.DEPLOYMENT, isolation.PREDICTION
DATASPACE = EX + "plant-dataspace"
ASSET, AGREED = EX + "offered-asset", EX + "agreed-asset"
CALLBACK_KEY_PATH = "dataspace/callback-key"
NOT_FOUND = "The body does not name one of this account's workspaces"
DEFAULT_KEPT = "DefaultWorkspace cannot be deleted"
WAIT = 5


# ----------------------------------------------------------------- service


@pytest.fixture
def registry_path(tmp_path, monkeypatch):
    path = tmp_path / "workspace.json"
    monkeypatch.setenv("WORKSPACE_PATH", str(path))
    return path


def _names(service, username):
    return [w.name for w in service.list_workspaces(User(username=username))]


def _current(service, username):
    return service.get_current_workspace(User(username=username))


def test_service_deleting_the_current_workspace_makes_default_current(
    registry_path,
):
    service = WorkspaceService()
    alice = User(username="alice")
    service.get_current_workspace(alice)  # DefaultWorkspace
    plant = service.create_workspace(alice, "Plant")
    current = service.delete_workspace(alice, plant)
    assert current.name == "DefaultWorkspace" and current.is_default
    assert _names(service, "alice") == ["DefaultWorkspace"]
    assert WorkspaceService().get_current_workspace(alice).name == "DefaultWorkspace"


def test_service_creates_default_workspace_when_the_account_has_none(
    registry_path,
):
    """An account whose first request was a create-only switch has no
    DefaultWorkspace: deleting its current workspace creates it in the same
    change, so the account keeps its graph name (BE-13)."""
    service = WorkspaceService()
    alice = User(username="alice")
    plant = service.create_workspace(alice, "Plant", create_only=True)
    writes = []
    real_save = service._save_workspaces
    service._save_workspaces = lambda w: (writes.append(copy.deepcopy(w)), real_save(w))
    current = service.delete_workspace(alice, plant)
    assert current.name == "DefaultWorkspace"
    assert current.uri == f"{KG_NS}alice/DefaultWorkspace"
    assert len(writes) == 1  # one registry change
    assert list(writes[0]["alice"]) == ["DefaultWorkspace"]
    # The account still owns its graph name: another one mapping to it is
    # refused.
    assert graph_name_owners(WorkspaceService().workspaces)["alice"] == "alice"


def test_service_deleting_another_workspace_keeps_the_current_one(registry_path):
    service = WorkspaceService()
    alice = User(username="alice")
    service.get_current_workspace(alice)
    plant = service.create_workspace(alice, "Plant")
    service.create_workspace(alice, "Line")
    assert service.delete_workspace(alice, plant).name == "Line"
    assert _names(service, "alice") == ["DefaultWorkspace", "Line"]


def test_service_never_deletes_default_workspace(registry_path):
    service = WorkspaceService()
    alice = User(username="alice")
    default = service.get_current_workspace(alice)
    service.create_workspace(alice, "Plant")
    stored = registry_path.read_bytes()
    with pytest.raises(DefaultWorkspaceKept):
        service.delete_workspace(alice, default)
    assert registry_path.read_bytes() == stored


@pytest.mark.parametrize("uri", [f"{KG_NS}alice/Plant", "http://example.org/other"])
def test_service_keeps_a_workspace_whose_graph_is_not_its_own(registry_path, uri):
    """Two workspaces selecting one graph (or a graph that is not one of the
    account's) are not deleted: dropping the graph would empty the other."""
    service = WorkspaceService()
    alice = User(username="alice")
    service.get_current_workspace(alice)
    service.create_workspace(alice, "Plant")
    registry = copy.deepcopy(service.workspaces)
    registry["alice"]["Copy"] = {"name": "Copy", "uri": uri, "is_default": False}
    service._save_workspaces(registry)
    copy_ws = service.find_workspace(alice, "Copy")
    with pytest.raises(WorkspaceGraphShared):
        service.delete_workspace(alice, copy_ws)


def test_service_keeps_a_workspace_another_account_also_selects(registry_path):
    """A refused account of an older registry may select the same graph:
    dropping it would empty what that entry shows too."""
    service = WorkspaceService()
    alice = User(username="alice")
    service.get_current_workspace(alice)
    plant = service.create_workspace(alice, "Plant")
    registry = copy.deepcopy(service.workspaces)
    registry["alice."] = {
        "Plant": {"name": "Plant", "uri": plant.uri, "is_default": True}
    }
    service._save_workspaces(registry)
    with pytest.raises(WorkspaceGraphShared):
        service.delete_workspace(alice, plant)


def test_service_keeps_an_alias_of_another_workspaces_graph(registry_path):
    """An entry selecting the graph create_workspace makes for another name
    (here DefaultWorkspace's, with no DefaultWorkspace entry) is not
    deleted: DefaultWorkspace, created by the delete, would get the dropped
    graph."""
    service = WorkspaceService()
    alice = User(username="alice")
    service.create_workspace(alice, "Line", create_only=True)
    registry = copy.deepcopy(service.workspaces)
    registry["alice"]["Plant"] = {
        "name": "Plant",
        "uri": f"{KG_NS}alice/DefaultWorkspace",
        "is_default": False,
    }
    service._save_workspaces(registry)
    with pytest.raises(WorkspaceGraphShared):
        service.delete_workspace(alice, service.find_workspace(alice, "Plant"))


def test_service_a_workspace_created_again_may_run_again(registry_path):
    service = WorkspaceService()
    alice = User(username="alice")
    service.get_current_workspace(alice)
    plant = service.create_workspace(alice, "Plant")
    generation = runtime_registry.workspace_generation(plant.uri)
    runtime_registry.close_workspace(plant.uri)
    service.delete_workspace(alice, plant)
    assert runtime_registry.workspace_closed(plant.uri)
    service.create_workspace(alice, "Plant")
    assert not runtime_registry.workspace_closed(plant.uri)
    assert runtime_registry.workspace_generation(plant.uri) == generation + 1


# ------------------------------------------------------------------ routes


@pytest.fixture
def env(api, monkeypatch):
    """Alice's workspace ``Plant`` (current) with an MQTT connection and a
    streaming property, an AI deployment and inference property, and a
    dataspace offering two assets, one of them under a contract agreement.
    Invokers do not poll; the EDC is a fake."""
    api.setup_ai = sys.modules["sindit.ai_inference.setup_ai_inference"]
    api.setup_dataspace = sys.modules["sindit.dataspace.setup_dataspace"]
    api.connection_endpoints = sys.modules["sindit.api.connection_endpoints"]
    api.workspace_service = sys.modules[
        "sindit.initialize_authentication"
    ].workspaceService
    vaults = sys.modules["sindit.initialize_vault"].vault_service
    monkeypatch.setattr(api.setup_ai.AIModelInvoker, "_poll_loop", lambda self: None)
    monkeypatch.setattr(connector_dataspace, "EDCManagementClient", FakeEDC)
    registry = copy.deepcopy(api.workspace_service.workspaces)
    for store in (FakeEDC.assets, FakeEDC.contracts, FakeEDC.agreed):
        store.clear()
    api.kg_service.reset()

    response = api.client.post(
        "/ws/switch", params={"workspace_name": "Plant"}, headers=_auth(api)
    )
    assert response.status_code == 200, response.text
    api.plant = response.json()["uri"]
    kg = api.kg.for_graph(api.plant)
    api.plant_kg = kg
    for path, body in (
        (
            "/kg/connection",
            {"uri": CONNECTION, "type": "mqtt", "host": "broker.invalid", "port": 1883},
        ),
        ("/kg/streaming_property", isolation._streaming_property("alice's")),
        (
            "/ai_deployment/deployment",
            {"uri": DEPLOYMENT, "endpointUrl": "http://model.invalid/predict"},
        ),
        (
            "/ai_inference/property",
            {"uri": PREDICTION, "inferenceDeployment": {"uri": DEPLOYMENT}},
        ),
    ):
        response = api.client.post(path, json=body, headers=_auth(api))
        assert response.status_code == 200, (path, response.text)
    for uri in (ASSET, AGREED):
        kg.save_node(AbstractAsset(uri=uri, label="offered"))
    vaults.get_vault("alice").storeSecret(CALLBACK_KEY_PATH, "callback-key")
    node = DataspaceManagement(
        uri=DATASPACE,
        endpoint="http://edc.invalid/management",
        authenticationType="tokenbased",
        sinditApiBaseUrl="http://sindit.invalid:9017",
        sinditCallbackKeyPath=CALLBACK_KEY_PATH,
        dataspaceAssets=[URIRefNode(uri=ASSET), URIRefNode(uri=AGREED)],
    )
    kg.save_node(node)
    assert api.setup_dataspace.update_dataspace_node(
        node, username="alice", kg_connector=kg
    )
    api.asset_ids = {
        uri: edc_asset_id(uri, DATASPACE, api.plant) for uri in (ASSET, AGREED)
    }
    assert set(api.asset_ids.values()) <= set(FakeEDC.assets)
    FakeEDC.agreed.add(api.asset_ids[AGREED])
    yield api

    for module, names in (
        (api.connectors, ("connections", "properties")),
        (api.setup_ai, ("ai_model_invokers", "ai_inference_properties")),
    ):
        for name in names:
            for runtime in list(getattr(module, name).values()):
                if hasattr(runtime, "stop"):
                    runtime.stop(no_update_connection_status=True)
            getattr(module, name).clear()
    api.connectors._orphaned_properties.clear()
    api.setup_ai._orphaned_properties.clear()
    for connector in api.setup_dataspace.dataspace_connectors.values():
        connector.stop(no_update_connection_status=True)
    api.setup_dataspace.dataspace_connectors.clear()
    for name in ("_unlisted_workspaces", "_incomplete", "_refused"):
        getattr(api.setup_dataspace, name).clear()
    for name in ("_not_started", "_lazy_retry_at"):
        getattr(api.setup_dataspace, name).clear()
    api.setup_dataspace._initialized_workspaces.clear()
    api.connection_endpoints._refreshes_running.clear()
    runtime_registry._closed_workspaces.clear()
    api.workspace_service._save_workspaces(registry)
    api.kg_service.reset()


def _auth(api, user="alice"):
    return isolation._auth(api, user)


def _delete(api, workspace, user="alice", client=None, **headers):
    return (client or api.client).request(
        "DELETE",
        "/ws/workspace",
        json={"workspace": workspace},
        headers={**_auth(api, user), **headers},
    )


def _runtimes(api, graph):
    """The registry keys of ``graph``'s runtimes, in every registry."""
    keys = [
        *api.connectors.connections,
        *api.connectors.properties,
        *api.connectors._orphaned_properties,
        *api.setup_ai.ai_model_invokers,
        *api.setup_ai.ai_inference_properties,
        *api.setup_ai._orphaned_properties,
    ]
    keys = [key for key in keys if key[0] == graph]
    keys += [
        key
        for key in api.setup_dataspace.dataspace_connectors
        if key.startswith(f"{graph}::")
    ]
    return keys


def _unreadable(self, *args, **kwargs):
    raise GraphDBQueryError("down")


def _until(condition):
    deadline = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _triples(api, graph):
    return len(api.kg_service.dataset.graph(URIRef(graph)))


def _names_listed(api, user="alice"):
    response = api.client.get("/ws/list", headers=_auth(api, user))
    assert response.status_code == 200
    return [w["name"] for w in response.json()]


def test_delete_stops_the_runtimes_withdraws_offers_and_drops_the_graph(env, caplog):
    api = env
    graph = api.plant
    connector = api.connectors.connections[(graph, CONNECTION)]
    invoker = api.setup_ai.ai_model_invokers[(graph, DEPLOYMENT)]
    dataspace = api.setup_dataspace.dataspace_connectors[f"{graph}::{DATASPACE}"]
    assert _runtimes(api, graph) and _triples(api, graph)
    contracts = {
        uri: contract_definition_id_for(asset_id)
        for uri, asset_id in api.asset_ids.items()
    }
    assert set(contracts.values()) <= set(FakeEDC.contracts)

    with caplog.at_level(logging.DEBUG):
        response = _delete(api, "Plant")

    assert response.status_code == 200, response.text
    assert response.json()["name"] == "DefaultWorkspace"
    assert response.json()["is_default"] is True
    assert _runtimes(api, graph) == []
    assert connector.retired and invoker.retired
    assert not dataspace.is_connected
    # Offers withdrawn; the asset an agreement references stays (decision 11).
    assert not set(contracts.values()) & set(FakeEDC.contracts)
    assert api.asset_ids[ASSET] not in FakeEDC.assets
    assert api.asset_ids[AGREED] in FakeEDC.assets
    assert _triples(api, graph) == 0
    assert _names_listed(api) == ["DefaultWorkspace"]
    response = api.client.get("/ws/get", headers=_auth(api))
    assert response.json()["name"] == "DefaultWorkspace"
    # The account is named by its reference, the workspace not at all (B4.2).
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert account_ref("alice") in text
    assert "Plant" not in text and "alice" not in text.replace(account_ref("alice"), "")


@pytest.mark.parametrize("by", ["name", "uri"])
def test_x_workspace_naming_a_deleted_workspace_answers_403(env, by):
    api = env
    named = "Plant" if by == "name" else api.plant
    assert _delete(api, named).status_code == 200
    response = api.client.get("/ws/get", headers={**_auth(api), "X-Workspace": named})
    assert response.status_code == 403


def test_deleting_another_workspace_keeps_the_current_one(env):
    api = env
    response = api.client.post(
        "/ws/switch", params={"workspace_name": "Line"}, headers=_auth(api)
    )
    assert response.status_code == 200
    response = _delete(api, "Plant")
    assert response.status_code == 200
    assert response.json()["name"] == "Line"
    assert _names_listed(api) == ["DefaultWorkspace", "Line"]


def test_default_workspace_is_never_deleted(env):
    api = env
    default = api.workspaces["alice"]
    before = _triples(api, default), copy.deepcopy(api.workspace_service.workspaces)
    for named in ("DefaultWorkspace", default):
        response = _delete(api, named)
        assert response.status_code == 409
        assert response.json() == {"detail": DEFAULT_KEPT}
    assert (_triples(api, default), api.workspace_service.workspaces) == before


@pytest.mark.parametrize(
    "named", ["Unknown", "bob-workspace", f"{KG_NS}bob/DefaultWorkspace", ""]
)
def test_an_unknown_or_another_accounts_workspace_answers_404(env, named):
    api = env
    if named == "bob-workspace":
        named = api.workspaces["bob"]
    registry = copy.deepcopy(api.workspace_service.workspaces)
    response = _delete(api, named)
    assert response.status_code == 404
    assert response.json() == {"detail": NOT_FOUND}
    assert api.workspace_service.workspaces == registry
    assert _runtimes(api, api.plant)


def test_the_workspace_is_named_in_the_body_only(env):
    api = env
    response = api.client.request(
        "DELETE", "/ws/workspace", params={"workspace": "Plant"}, headers=_auth(api)
    )
    assert response.status_code == 422
    assert "Plant" in _names_listed(api)


def test_a_running_refresh_answers_409_and_changes_nothing(env):
    api = env
    api.connection_endpoints._refreshes_running.add(("alice", api.plant))
    response = _delete(api, "Plant")
    assert response.status_code == 409
    assert "refresh" in response.json()["detail"]
    assert "Plant" in _names_listed(api)
    assert (api.plant, CONNECTION) in api.connectors.connections
    assert not runtime_registry.workspace_closed(api.plant)


def test_a_failed_graph_drop_keeps_the_workspace_and_a_retry_finishes(env, monkeypatch):
    api = env

    def fails(self):
        raise GraphDBQueryError("The knowledge graph did not apply the update")

    with monkeypatch.context() as m:
        m.setattr(SINDITKGConnector, "drop_workspace_graph", fails)
        response = _delete(api, "Plant")
    assert response.status_code == 503
    assert "Plant" in _names_listed(api)
    assert _runtimes(api, api.plant) == []  # stopped
    assert not runtime_registry.workspace_closed(api.plant)  # may run again
    # Its dataspace still counts as not running: a callback naming no
    # workspace is not resolved for its URI.
    assert api.setup_dataspace.dataspace_ownership_unknown(DATASPACE)

    response = _delete(api, "Plant")
    assert response.status_code == 200, response.text
    assert _triples(api, api.plant) == 0
    assert _names_listed(api) == ["DefaultWorkspace"]
    assert not api.setup_dataspace.dataspace_ownership_unknown(DATASPACE)


def test_a_graphdb_timeout_answers_504_and_keeps_the_workspace(env, monkeypatch):
    api = env

    def times_out(self, *args, **kwargs):
        raise GraphDBTimeoutError("timed out")

    monkeypatch.setattr(SINDITKGConnector, "get_dataspace_node_uris", times_out)
    response = _delete(api, "Plant")
    assert response.status_code == 504
    assert "Plant" in _names_listed(api)
    assert _triples(api, api.plant)


def test_a_removal_not_yet_on_disk_stays_deleted(env, monkeypatch):
    """The registry file was replaced but not flushed: the workspace is gone
    from the list, so it stays closed (a write that waited answers 403)."""
    api = env
    real_write = workspace_module.write_private_file

    def not_durable(path, data):
        real_write(path, data)
        raise NotDurableError("not flushed")

    monkeypatch.setattr(workspace_module, "write_private_file", not_durable)
    response = _delete(api, "Plant")
    assert response.status_code == 500
    monkeypatch.setattr(workspace_module, "write_private_file", real_write)
    assert _names_listed(api) == ["DefaultWorkspace"]
    assert runtime_registry.workspace_closed(api.plant)
    assert not api.setup_dataspace.dataspace_ownership_unknown(DATASPACE)


def test_a_write_waiting_behind_the_delete_answers_403(env, monkeypatch):
    """A request that resolved the workspace before the delete and waited for
    its lock writes nothing into the dropped graph."""
    api = env
    dropping, go_on = threading.Event(), threading.Event()
    real_drop = SINDITKGConnector.drop_workspace_graph

    def slow_drop(self):
        dropping.set()
        assert go_on.wait(WAIT)
        return real_drop(self)

    monkeypatch.setattr(SINDITKGConnector, "drop_workspace_graph", slow_drop)
    queued = threading.Event()
    real_acquire = workspace_writes.WorkspaceWriteLock.acquire

    async def acquire(self):
        if self._held:
            queued.set()  # it waits behind the delete
        await real_acquire(self)

    monkeypatch.setattr(workspace_writes.WorkspaceWriteLock, "acquire", acquire)
    with ThreadPoolExecutor(2) as pool:
        delete = pool.submit(_delete, api, "Plant")
        assert dropping.wait(WAIT)
        write = pool.submit(
            api.client.post,
            "/kg/asset",
            json={"uri": EX + "late-asset", "label": "late"},
            headers={**_auth(api), "X-Workspace": "Plant"},
        )
        assert queued.wait(WAIT)
        go_on.set()
        assert delete.result(WAIT).status_code == 200
        assert write.result(WAIT).status_code == 403
    assert _triples(api, api.plant) == 0


def test_a_startup_loading_racing_the_delete_leaves_nothing_running(env, monkeypatch):
    """The delete waits for the workspace's startup loading. The start the
    loading queued, and a property update under way (a refresh's), which run
    while the delete has stopped the runtimes but not yet dropped the graph,
    install nothing (before, the property update built its connection again,
    which ran on after the delete)."""
    api = env
    graph = api.plant
    kg = api.plant_kg
    api.connectors.stop_workspace_connectors(graph)  # as after a restart
    pool = isolation.QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)
    loads = api.connectors.plan_startup_loading([graph])
    real_drop = SINDITKGConnector.drop_workspace_graph
    queued = []

    def drop_after_the_racing_work(self):
        queued.append(len(pool.queued))
        pool.drain()
        api.connectors.update_property_node(
            URIRefNode(uri=PROPERTY),
            replace=False,
            username="alice",
            kg_connector=kg,
            reload=True,
        )
        return real_drop(self)

    monkeypatch.setattr(
        SINDITKGConnector, "drop_workspace_graph", drop_after_the_racing_work
    )
    with ThreadPoolExecutor(1) as executor:
        delete = executor.submit(_delete, api, "Plant")
        # It waits for the loading (a callback on its future), not the lock.
        _until(lambda: loads[graph]._done_callbacks)
        assert not delete.done()
        api.connectors.initialize_connections_and_properties(
            replace=False, async_start=True, username="alice", kg_connector=kg
        )
        api.connectors._resolve(loads[graph])
        assert delete.result(WAIT).status_code == 200
    assert queued == [1]  # the connection's start ran during the delete
    pool.drain()
    assert _runtimes(api, graph) == []


def test_a_closed_workspace_gets_no_runtime(env):
    """Each registry checks where it installs: a connection, an AI
    deployment and a dataspace of a workspace being deleted are not built
    (or are stopped again), and nothing starts."""
    api = env
    graph = api.plant
    kg = api.plant_kg
    for stop in (
        api.connectors.stop_workspace_connectors,
        api.setup_ai.stop_workspace_invokers,
    ):
        stop(graph)
    api.setup_dataspace.take_down_workspace_dataspaces("alice", kg_connector=kg)
    runtime_registry.close_workspace(graph)

    assert (
        api.connectors.update_connection_node(
            Connection(uri=CONNECTION), username="alice", kg_connector=kg, reload=True
        )
        is None
    )
    assert (
        api.setup_ai.update_deployment_invoker(
            AIModelDeployment(uri=DEPLOYMENT),
            username="alice",
            kg_connector=kg,
            reload=True,
        )
        is None
    )
    node = kg.get_dataspace_node_by_uri(DATASPACE)
    assert (
        api.setup_dataspace.update_dataspace_node(
            node, username="alice", kg_connector=kg
        )
        is None
    )
    assert _runtimes(api, graph) == []
    # A loading that overlaps the delete records nothing for the workspace.
    api.setup_dataspace.forget_workspace_dataspaces(graph, [DATASPACE])
    api.setup_dataspace.start_missing_dataspaces("alice", kg)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(SINDITKGConnector, "get_dataspace_node_uris", _unreadable)
        api.setup_dataspace.load_dataspaces_for_current_graph(
            force=True, username="alice", kg_connector=kg
        )
    assert graph not in api.setup_dataspace._unlisted_workspaces
    assert not api.setup_dataspace.dataspace_ownership_unknown(DATASPACE)


def test_a_workspace_created_again_starts_empty_and_runs(env):
    api = env
    assert _delete(api, "Plant").status_code == 200
    response = api.client.post(
        "/ws/switch", params={"workspace_name": "Plant"}, headers=_auth(api)
    )
    assert response.status_code == 200
    assert _triples(api, api.plant) == 0
    response = api.client.post(
        "/kg/connection",
        json={
            "uri": CONNECTION,
            "type": "mqtt",
            "host": "broker.invalid",
            "port": 1883,
        },
        headers=_auth(api),
    )
    assert response.status_code == 200
    assert (api.plant, CONNECTION) in api.connectors.connections


def test_the_route_is_documented_with_a_body(env):
    operation = env.client.get("/openapi.json").json()["paths"]["/ws/workspace"]
    delete = operation["delete"]
    assert delete["requestBody"]["required"] is True
    assert not [p for p in delete.get("parameters", []) if p["in"] == "query"]
    assert {"200", "404", "409"} <= set(delete["responses"])


def test_a_dataspace_that_does_not_run_has_its_offers_withdrawn(env):
    """As DELETE /dataspace/management: without a running connector, the
    offers are withdrawn through one built from the node for this only."""
    api = env
    api.setup_dataspace.remove_dataspace_node(DATASPACE, workspace_uri=api.plant)
    contract = contract_definition_id_for(api.asset_ids[ASSET])
    assert contract in FakeEDC.contracts
    assert _delete(api, "Plant").status_code == 200
    assert contract not in FakeEDC.contracts
    assert api.asset_ids[ASSET] not in FakeEDC.assets
    assert api.asset_ids[AGREED] in FakeEDC.assets


def test_a_deleted_workspaces_requests_and_runtimes_stay_out_of_a_new_one(env):
    """A write or runtime bound to the deleted workspace is refused also once
    a workspace with the same graph was created again; the new workspace's
    are not."""
    api = env
    old_kg = api.plant_kg
    assert _delete(api, "Plant").status_code == 200
    response = api.client.post(
        "/ws/switch", params={"workspace_name": "Plant"}, headers=_auth(api)
    )
    assert response.status_code == 200
    new_kg = api.kg.for_graph(api.plant)
    api.plant_kg.save_node(
        Connection(uri=CONNECTION, type="mqtt", host="broker.invalid", port=1883)
    )
    ran = []

    @workspace_writes.one_write_per_workspace
    def write(workspace):
        ran.append(workspace.kg)

    with pytest.raises(HTTPException) as refused:
        asyncio.run(write(workspace=types.SimpleNamespace(uri=api.plant, kg=old_kg)))
    assert refused.value.status_code == 403
    asyncio.run(write(workspace=types.SimpleNamespace(uri=api.plant, kg=new_kg)))
    assert ran == [new_kg]
    assert (
        api.connectors.update_connection_node(
            Connection(uri=CONNECTION),
            username="alice",
            kg_connector=old_kg,
            reload=True,
        )
        is None
    )
    running = api.connectors.update_connection_node(
        Connection(uri=CONNECTION), username="alice", kg_connector=new_kg, reload=True
    )
    assert running
    # A stale replace or load of the deleted workspace changes nothing of
    # the new one, and records nothing for its graph.
    assert (
        api.connectors.update_connection_node(
            Connection(uri=CONNECTION),
            username="alice",
            kg_connector=old_kg,
            reload=True,
        )
        is None
    )
    assert api.connectors.connections[(api.plant, CONNECTION)] is running
    assert not running.retired
    with pytest.MonkeyPatch.context() as m:
        m.setattr(SINDITKGConnector, "get_dataspace_node_uris", _unreadable)
        api.setup_dataspace.load_dataspaces_for_current_graph(
            force=True, username="alice", kg_connector=old_kg
        )
    assert api.plant not in api.setup_dataspace._unlisted_workspaces


def test_a_request_binds_the_workspace_it_found(env, monkeypatch):
    """A delete and a new workspace of the same name made while a request
    looks its workspace up: the request is bound to the one it found (the
    deleted one) and writes nothing into the new one."""
    api = env
    service = api.workspace_service
    alice = User(username="alice")
    record = service.find_workspace(alice, "Plant")
    real_find = service.find_workspace
    meanwhile = []
    closed = threading.Event()

    def delete_and_create():
        runtime_registry.close_workspace(api.plant)
        closed.set()
        service.delete_workspace(alice, record)
        service.create_workspace(alice, "Plant")

    def find(user, workspace):
        found = real_find(user, workspace)
        if not meanwhile:
            meanwhile.append(threading.Thread(target=delete_and_create))
            meanwhile[0].start()
            assert closed.wait(WAIT)  # the old graph is closed now
            meanwhile[0].join(0.3)  # done now, unless it waits for the lookup
        return found

    monkeypatch.setattr(service, "find_workspace", find)
    response = api.client.post(
        "/kg/asset",
        json={"uri": EX + "late-asset", "label": "late"},
        headers={**_auth(api), "X-Workspace": "Plant"},
    )
    meanwhile[0].join(WAIT)
    assert response.status_code == 403
    assert (URIRef(EX + "late-asset"), None, None) not in api.kg_service.dataset.graph(
        URIRef(api.plant)
    )


def test_another_workspaces_dataspace_with_a_longer_graph_uri_is_left_alone(env):
    api = env
    other = types.SimpleNamespace(uri=DATASPACE, stopped=[])
    other.stop = lambda **kwargs: other.stopped.append(True)
    key = f"{api.plant}::extra::{DATASPACE}"
    api.setup_dataspace.dataspace_connectors[key] = other
    try:
        assert _delete(api, "Plant").status_code == 200
        assert api.setup_dataspace.dataspace_connectors.get(key) is other
        assert other.stopped == []
    finally:
        api.setup_dataspace.dataspace_connectors.pop(key, None)


def test_an_s3_connector_stops_its_thread_when_its_client_fails_to_close():
    connector = S3Connector(
        host="minio.invalid",
        port=9000,
        access_key_id="test-only",
        secret_access_key="test-only",
    )

    class FailingClient:
        def close(self):
            raise RuntimeError("close failed")

    connector.client = FailingClient()
    connector.thread = threading.Thread(target=connector._stop_event.wait, daemon=True)
    connector.thread.start()
    thread = connector.thread
    connector.stop(no_update_connection_status=True)
    thread.join(WAIT)
    assert not thread.is_alive()


@pytest.mark.parametrize("loader", ["lazy", "startup"])
def test_a_load_whose_workspace_was_deleted_meanwhile_records_nothing(
    env, monkeypatch, loader
):
    """A load that lists the dataspaces while the workspace is deleted and
    created again does not mark the new workspace as loaded."""
    api = env
    graph = api.plant
    old_kg = api.plant_kg

    def deleted_and_created_meanwhile(self, *args, **kwargs):
        runtime_registry.close_workspace(graph)
        runtime_registry.new_workspace(graph)
        return []

    monkeypatch.setattr(
        SINDITKGConnector, "get_dataspace_node_uris", deleted_and_created_meanwhile
    )
    api.setup_dataspace._initialized_workspaces.discard(graph)
    if loader == "lazy":
        api.setup_dataspace.load_dataspaces_for_current_graph(
            force=True, username="alice", kg_connector=old_kg
        )
    else:
        api.setup_dataspace.start_missing_dataspaces("alice", old_kg)
    assert graph not in api.setup_dataspace._initialized_workspaces


def test_a_switch_binds_the_workspace_it_created(env, monkeypatch):
    """A delete and a new workspace of the same name made while a switch
    selects its workspace: the switch loads (and restarts) nothing of the
    new one."""
    api = env
    service = api.workspace_service
    alice = User(username="alice")
    record = service.find_workspace(alice, "Plant")
    real_create = service.create_workspace
    meanwhile, loads = [], []
    closed = threading.Event()
    real_start = api.setup_dataspace._start_dataspaces

    def delete_and_create():
        runtime_registry.close_workspace(api.plant)
        closed.set()
        service.delete_workspace(alice, record)
        real_create(alice, "Plant")

    def create(user, name, create_only=False):
        created = real_create(user, name, create_only=create_only)
        if not meanwhile:
            meanwhile.append(threading.Thread(target=delete_and_create))
            meanwhile[0].start()
            assert closed.wait(WAIT)  # the old graph is closed now
            meanwhile[0].join(0.3)  # done now, unless it waits for the switch
        return created

    def start(kg_connector, *args, **kwargs):
        loads.append(kg_connector.get_graph_uri())
        return real_start(kg_connector, *args, **kwargs)

    monkeypatch.setattr(service, "create_workspace", create)
    monkeypatch.setattr(api.setup_dataspace, "_start_dataspaces", start)
    response = api.client.post(
        "/ws/switch", params={"workspace_name": "Plant"}, headers=_auth(api)
    )
    meanwhile[0].join(WAIT)
    assert response.status_code == 200
    assert loads == []
