import contextlib
import logging
import threading
import time
from typing import Any, List

from fastapi import Depends, Header, HTTPException, Query
from pydantic import BaseModel

from sindit.api.api import app
from sindit.api.errors import api_error
from sindit.api.authentication_endpoints import (
    RequestWorkspace,
    get_request_workspace,
)
from sindit.api.create_only import Overwrite, node_exists_error
from sindit.api.paging import Limit
from sindit.api.workspace_writes import one_write_per_workspace
from sindit.common.semantic_knowledge_graph.rdf_model import (
    UnknownNodeClass,
    URIRefNode,
)
from sindit.dataspace.connector_dataspace import (
    NOT_PUBLISHABLE,
    NOT_RUNNING,
    OWNED_ELSEWHERE,
    PUBLISH_FAILED,
    UNPUBLISH_FAILED,
    UNPUBLISH_REASONS,
    _extract_node_uris,
    is_publishable,
)
from sindit.dataspace.edc_client import EDCAssetOwnedElsewhere
from sindit.dataspace.edc_mapping import asset_belongs_to, redact_asset_secrets
from sindit.dataspace.setup_dataspace import (
    _connector_key,
    dataspace_connectors,
    dataspace_lock,
    forget_dataspace,
    legacy_callback_candidates,
    load_dataspaces_for_current_graph,
    reconcile_dataspace,
    start_all_dataspaces,
    take_down_dataspace,
    update_dataspace_node,
)
from sindit.initialize_authentication import workspaceService
from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.knowledge_graph.dataspace_model import DataspaceManagement
from sindit.knowledge_graph.kg_connector import NodeExists, NodeNotFound
from sindit.knowledge_graph.sparql_values import InvalidSparqlValue, sparql_iri
from sindit.util.log import log_error, logger, node_ref
from sindit.util.outbound import check_configured

# Depth at which the callback serves a published node (the node and its direct
# triples). Fixed: a ``depth`` query parameter is ignored (BE-05).
CALLBACK_NODE_DEPTH = 1


def _load_dataspaces(
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> RequestWorkspace:
    """Dependency: the caller's workspace (read once per request by the login
    dependency), with its dataspace connectors loaded. ``kg`` reads and
    writes that workspace's graph only (BE-01)."""
    load_dataspaces_for_current_graph(
        username=workspace.user.username, kg_connector=workspace.kg
    )
    return workspace


# Seconds a callback for a dataspace that does not run waits for the first
# startup attempt of its workspace (BE-21).
CALLBACK_STARTUP_WAIT = 20.0


class _StartupLoading:
    """The startup loading of one app lifespan (BE-21): its stop event, its
    coordinator thread and, per workspace graph, an event set when the
    workspace's first attempt has ended."""

    def __init__(self):
        self.stop = threading.Event()
        self.loader: threading.Thread | None = None
        self.first_attempts: dict[str, threading.Event] = {}

    def wait_for(self, workspace_uri: str | None, timeout: float) -> None:
        """Wait (up to ``timeout`` in all) until the first attempt of
        ``workspace_uri`` (of every workspace when ``None``) has ended."""
        if workspace_uri is not None:
            events = [self.first_attempts.get(workspace_uri)]
        else:
            events = list(self.first_attempts.values())
        deadline = time.monotonic() + timeout
        for event in events:
            if event is not None:
                event.wait(max(0.0, deadline - time.monotonic()))

    def waiting(self, workspace_uri: str | None) -> bool:
        """Whether a first attempt (of ``workspace_uri``, or of any
        workspace) has not ended yet."""
        if workspace_uri is not None:
            event = self.first_attempts.get(workspace_uri)
            return event is not None and not event.is_set()
        return any(not e.is_set() for e in self.first_attempts.values())


_startup = _StartupLoading()


def _start_dataspaces_at_startup() -> None:
    """Start the dataspace connectors of every stored workspace, so the EDC
    callback works after a restart before the owner sends a request (BE-21).

    The workspaces are read here; their dataspaces are started in the
    background (``start_all_dataspaces``: a few workspaces at a time, each
    bound to its workspace graph and with its owner's vault, tried again
    while one of its dataspaces does not run), so startup does not wait for
    GraphDB, the vault or an EDC. A callback that arrives before its
    workspace's first attempt has ended waits for it. The requests' loading
    (``_load_dataspaces``) stays as the fallback.
    """
    global _startup
    _startup.stop.set()  # an earlier lifespan's loading, if any
    _startup = startup = _StartupLoading()
    workspaces = []
    try:
        stored = workspaceService.stored_workspaces()
    except Exception as e:  # noqa: BLE001
        log_error("Dataspaces not started at startup", e)
        return
    for username, workspace_uri in stored:
        try:
            kg = sindit_kg_connector.for_graph(workspace_uri.strip())
        except Exception as e:  # noqa: BLE001
            log_error("Dataspaces of a stored workspace not started", e)
            continue
        workspaces.append((username, kg))
        startup.first_attempts[kg.get_graph_uri()] = threading.Event()
    startup.loader = threading.Thread(
        target=start_all_dataspaces,
        args=(workspaces,),
        kwargs={"stop": startup.stop, "first_attempts": startup.first_attempts},
        name="dataspace-startup",
        daemon=True,
    )
    startup.loader.start()
    logger.info("Starting the dataspaces of %d workspace(s)", len(workspaces))


def _stop_startup_loading() -> None:
    _startup.stop.set()


# Starlette 1.x has no app-level event handlers; FastAPI keeps them on its router.
app.router.add_event_handler("startup", _start_dataspaces_at_startup)
app.router.add_event_handler("shutdown", _stop_startup_loading)


class DataspacePublishRequest(BaseModel):
    node_uris: List[str]


def _get_dataspace_node_or_404(uri: str, ws: RequestWorkspace) -> DataspaceManagement:
    """Load the caller's DataspaceManagement node from their workspace.

    Its ``sinditWorkspaceUri`` is set to that workspace, the graph it was read
    from: nodes saved before BE-04 may name another workspace.
    """
    # ``DataspaceManagement`` is not part of ``NodeURIClassMapping``
    # (which is what ``load_node_by_uri`` uses by default), so we go through
    # the dedicated dataspace loader that wires the right ``uri_class_mapping``.
    try:
        node = ws.kg.get_dataspace_node_by_uri(uri)
    except Exception as e:
        # Not stored or of another class: 404; GraphDB down: 503 (BE-32).
        raise api_error(e, "loading dataspace node")
    if not isinstance(node, DataspaceManagement):
        raise HTTPException(
            status_code=404, detail=f"DataspaceManagement node {uri} not found"
        )
    node.sinditWorkspaceUri = ws.uri
    return node


@app.get("/dataspace/types", tags=["Dataspace"])
def get_all_dataspace_node_types(
    ws: RequestWorkspace = Depends(_load_dataspaces),
) -> list:
    """
    Get all dataspace node types.
    """
    try:
        return ws.kg.get_all_dataspace_node_types()
    except Exception as e:
        raise api_error(e, "getting dataspace node types")


@app.get("/dataspace", tags=["Dataspace"])
def get_all_dataspace_nodes(
    ws: RequestWorkspace = Depends(get_request_workspace),
    skip: int = 0,
    limit: Limit = 10,
) -> List[DataspaceManagement]:
    """
    Get all dataspace nodes.
    """
    # Loaded here, not as a dependency: FastAPI runs dependencies before it
    # validates the query, so a refused ``limit`` would still load (B6.7).
    _load_dataspaces(workspace=ws)
    try:
        return ws.kg.get_all_dataspace_nodes(skip=skip, limit=limit)
    except Exception as e:
        raise api_error(e, "getting dataspace nodes")


@app.post("/dataspace/management", tags=["Dataspace"])
@one_write_per_workspace
def create_dataspace_management(
    payload: DataspaceManagement,
    overwrite: Overwrite = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """Create a DataspaceManagement node and start its connector; with
    ``overwrite=true``, update one and restart its connector.

    If a node is stored under the URI and ``overwrite`` is not true, nothing
    is saved or restarted and the answer is 409 (X-01, decision 3).

    **System-managed fields** — the following fields in the request body are
    always overwritten by the server and any client-supplied values are ignored:

    - ``isActive``: reflects EDC reachability; updated after each health-check.
    - ``dataspaceAssets``: managed via ``POST /dataspace/publish`` and
      ``DELETE /dataspace/publish``.

    - ``sinditWorkspaceUri``: always the calling user's current workspace
      URI (e.g. ``http://sindit.sintef.no/2.0#admin/default``), the workspace
      the node is saved in. The field is still accepted for compatibility,
      but a client value is ignored.

    The EDC connector is started immediately after the node is saved and
    ``isActive`` is updated to reflect whether the EDC Management API is
    reachable.
    """
    try:
        # An EDC endpoint the outbound policy refuses: 422, nothing saved
        # (BE-69).
        check_configured(payload.endpoint, url=True)
    except Exception as e:
        raise api_error(e, "creating dataspace management node")
    if not overwrite:
        # Before the workspace's dataspaces are loaded: a refused request
        # starts or syncs none of them (X-01).
        try:
            workspace.kg.check_new(payload)
        except NodeExists as e:
            raise node_exists_error(e)
        except Exception as e:
            raise api_error(e, "creating dataspace management node")
    _load_dataspaces(workspace=workspace)
    # One change of this dataspace at a time (startup retries too, BE-21).
    with _management_lock(workspace, payload):
        try:
            # Preserve system-managed fields from the existing node (if any).
            # dataspaceAssets is managed via /dataspace/publish endpoints only.
            # isActive is managed via /dataspace/test_connection only.
            existing: DataspaceManagement | None = None
            if payload.uri:
                try:
                    existing = workspace.kg.get_dataspace_node_by_uri(str(payload.uri))
                except (NodeNotFound, UnknownNodeClass):
                    # None stored, or a node of another class (the save
                    # refuses it). A failed read raises: saving then would
                    # clear the published list (BE-32).
                    existing = None
            if isinstance(existing, DataspaceManagement):
                payload.isActive = existing.isActive
                payload.dataspaceAssets = existing.dataspaceAssets
            else:
                payload.isActive = None
                payload.dataspaceAssets = None
            # Workspace URI: always the caller's own workspace (BE-04).
            if payload.sinditWorkspaceUri and (
                str(payload.sinditWorkspaceUri).strip() != workspace.uri
            ):
                logger.info(
                    "Ignoring client sinditWorkspaceUri for dataspace %s; "
                    "using the caller's workspace",
                    node_ref(payload.uri),
                )
            payload.sinditWorkspaceUri = workspace.uri
            result = workspace.kg.save_node(payload, overwrite=overwrite)
            if result:
                # Always (re)start the connector; isActive is a system-maintained
                # status reflecting EDC reachability, not user intent.
                update_dataspace_node(
                    payload,
                    replace=True,
                    username=workspace.user.username,
                    kg_connector=workspace.kg,
                )
            return {"result": result}
        except NodeExists as e:
            raise node_exists_error(e)
        except Exception as e:
            raise api_error(e, "creating dataspace management node")


@app.delete("/dataspace/management", tags=["Dataspace"])
@one_write_per_workspace
def delete_dataspace_management(
    uri: str,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """Delete a DataspaceManagement node.

    1. Stop the dataspace's connector, if it runs, and withdraw its offers
       (assets and contract definitions) of the nodes it publishes from the
       EDC (BE-20). Only offers this dataspace published in this workspace
       are withdrawn (B2.3b, decision 4); contract agreements are never
       deleted: an asset one references stays, no longer offered. If the
       EDC cannot be reached, the offers stay; the callback no longer serves
       them once the node is gone.
    2. Delete the ``DataspaceManagement`` node from the knowledge graph.

    The workspace's other dataspaces are not loaded or synced by this route.
    It runs after other writes in the workspace (a node delete that
    unpublishes through this dataspace, say). If the node cannot be deleted,
    the next request of the workspace starts the dataspace again, which
    publishes its listed nodes again.
    """
    ws = workspace
    # No lock is kept for unknown URIs.
    node_uri = str(_get_dataspace_node_or_404(uri, ws).uri)

    # Under the dataspace's lock: a start that read the node before it is
    # deleted cannot install its connector afterwards (BE-21).
    with dataspace_lock(ws.uri, node_uri):
        ds_node = _get_dataspace_node_or_404(node_uri, ws)
        # 1) Stop the connector and withdraw the dataspace's offers.
        take_down_dataspace(ds_node, ws.user.username, kg_connector=ws.kg)

        # 2) Delete the KG node.
        try:
            result = ws.kg.delete_node(node_uri)
        except Exception as e:
            reconcile_dataspace(ws.uri, node_uri)
            raise api_error(e, "deleting dataspace node")
        forget_dataspace(ws.uri, node_uri)
    return {"result": result}


@app.post("/dataspace/test_connection", tags=["Dataspace"])
@one_write_per_workspace
def test_dataspace_connection(
    uri: str,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """Health-check the EDC Management API and persist the result onto isActive.

    Runs after other writes in the workspace: it writes ``isActive`` and may
    start the dataspace's connector (B6.8)."""
    ws = workspace
    # Under the write lock: loading may start a connector, which writes
    # its status and syncs its offers (B6.8).
    _load_dataspaces(workspace=ws)
    _get_dataspace_node_or_404(uri, ws)  # no lock is kept for unknown URIs
    # Not while another change of this dataspace (an unpublish, say) is
    # under way (BE-21); the status write itself writes only isActive.
    with dataspace_lock(ws.uri, uri):
        node = _get_dataspace_node_or_404(uri, ws)
        try:
            connector = dataspace_connectors.get(_connector_key(ws.uri, str(node.uri)))
            if connector is None:
                connector = update_dataspace_node(
                    node,
                    replace=False,
                    username=ws.user.username,
                    kg_connector=ws.kg,
                )
            if connector is None:
                return {"healthy": False, "reason": "connector not started"}
            healthy = connector.client.health_check()
            connector.update_connection_status(healthy)
            return {"healthy": healthy}
        except Exception as e:
            raise api_error(e, "testing dataspace")


@app.post("/dataspace/publish", tags=["Dataspace"])
@one_write_per_workspace
def publish_nodes_to_dataspace(
    uri: str,
    payload: DataspacePublishRequest,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """Publish nodes to the EDC and add them to ``dataspaceAssets``.

    Every URI is checked first: it must be an absolute IRI of a node in the
    caller's workspace. The valid ones are published; only those whose
    publish succeeded are added to ``dataspaceAssets`` (BE-63); the offer of
    one that failed and was not listed before is withdrawn. The response
    lists the URIs ``requested``, those ``published``, and per URI that was
    not published the reason, in ``failed`` (``"invalid URI"``, ``"not
    found"``, ``"not publishable"`` for a node of a class a dataspace does
    not offer (``PUBLISHABLE_CLASSES``: assets and properties; also one that
    cannot be loaded), ``"dataspace not running"``, ``"owned by another dataspace or
    workspace"`` when the node's EDC asset is another dataspace's or
    workspace's, or ``"EDC publish failed"``).

    Runs after other writes in the workspace, so a node deleted meanwhile is
    not added.
    """
    ws = workspace
    # Under the write lock: loading may start a connector, which writes
    # its status and syncs its offers (B6.8).
    _load_dataspaces(workspace=ws)
    # One change of this dataspace at a time (startup retries too, BE-21).
    _get_dataspace_node_or_404(uri, ws)  # no lock is kept for unknown URIs
    with dataspace_lock(ws.uri, uri):
        ds_node = _get_dataspace_node_or_404(uri, ws)
        try:
            nodes, failed = _nodes_to_publish(ws, payload.node_uris)

            connector = None
            if nodes:
                connector = dataspace_connectors.get(
                    _connector_key(ws.uri, str(ds_node.uri))
                )
                if connector is None:
                    connector = update_dataspace_node(
                        ds_node,
                        replace=False,
                        username=ws.user.username,
                        kg_connector=ws.kg,
                    )
                # As stored now, before anything is published: a connector
                # started above may have written its status.
                ds_node = _get_dataspace_node_or_404(uri, ws)

            listed = set(_extract_node_uris(ds_node.dataspaceAssets))
            published: list[str] = []
            for node_uri, node in nodes.items():
                if connector is None:
                    failed[node_uri] = NOT_RUNNING
                    continue
                try:
                    connector.publish_node(node)
                except Exception as e:  # noqa: BLE001
                    log_error(
                        "Dataspace %s: publishing %s failed",
                        e,
                        node_ref(uri),
                        node_ref(node_uri),
                    )
                    failed[node_uri] = (
                        OWNED_ELSEWHERE
                        if isinstance(e, EDCAssetOwnedElsewhere)
                        else PUBLISH_FAILED
                    )
                    if node_uri not in listed:
                        # The asset may have been created without its
                        # contract definition: not offered, and not listed.
                        _withdraw(ws, uri, connector, [node_uri])
                    continue
                published.append(node_uri)

            _list_published(ws, ds_node, published, connector)
            return {
                "requested": payload.node_uris,
                "published": published,
                "failed": failed,
            }
        except Exception as e:
            raise api_error(e, "publishing to dataspace")


@app.delete("/dataspace/publish", tags=["Dataspace"])
@one_write_per_workspace
def unpublish_nodes_from_dataspace(
    uri: str,
    payload: DataspacePublishRequest,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """Remove nodes from ``dataspaceAssets`` and unpublish from EDC.

    The response lists the URIs ``requested``, those whose EDC asset was
    deleted in ``unpublished``, and per other URI the reason in ``failed``
    (``"not published"``, ``"agreements kept"`` for an asset a contract
    agreement references, which is no longer offered, ``"owned by another
    dataspace or workspace"``, ``"dataspace not running"`` or ``"EDC
    unpublish failed"``); 200 also when some or all fail, as for publish
    (B3.4c). Runs after other writes in the workspace (B6.8)."""
    ws = workspace
    # Under the write lock: loading may start a connector, which writes
    # its status and syncs its offers (B6.8).
    _load_dataspaces(workspace=ws)
    # One change of this dataspace at a time (startup retries too, BE-21).
    _get_dataspace_node_or_404(uri, ws)  # no lock is kept for unknown URIs
    with dataspace_lock(ws.uri, uri):
        ds_node = _get_dataspace_node_or_404(uri, ws)
        try:
            remove_set = {str(u) for u in payload.node_uris}
            removed = [
                u
                for u in _extract_node_uris(ds_node.dataspaceAssets)
                if u in remove_set
            ]
            # Only these members: the rest of the list and of the node are
            # left as stored when the update runs (BE-23).
            ws.kg.remove_node_values(
                DataspaceManagement(
                    uri=ds_node.uri,
                    dataspaceAssets=[URIRefNode(uri=u) for u in removed],
                ),
                ["dataspaceAssets"],
            )

            _key = _connector_key(ws.uri, str(ds_node.uri))
            connector = dataspace_connectors.get(_key)
            unpublished: list[str] = []
            failed: dict[str, str] = {}
            for node_uri in dict.fromkeys(payload.node_uris):
                if connector is None:
                    failed[node_uri] = NOT_RUNNING
                    continue
                # An asset kept for its agreements is not unpublished
                # (decision 11). A failure does not stop the other nodes.
                try:
                    outcome = connector.unpublish_node(node_uri)
                except Exception as e:  # noqa: BLE001
                    log_error("Offer of a node not withdrawn", e)
                    failed[node_uri] = UNPUBLISH_FAILED
                    continue
                if outcome == "deleted":
                    unpublished.append(node_uri)
                else:
                    failed[node_uri] = UNPUBLISH_REASONS[outcome]
            return {
                "requested": payload.node_uris,
                "unpublished": unpublished,
                "failed": failed,
            }
        except Exception as e:
            raise api_error(e, "unpublishing from dataspace")


@app.post("/dataspace/sync", tags=["Dataspace"])
@one_write_per_workspace
def sync_dataspace(
    uri: str,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """Reconcile the EDC catalog with this dataspace's ``dataspaceAssets``.

    Answers the counts ``local``, ``remote``, ``published`` and ``removed``,
    and in ``failed`` the reason per node URI whose offer is not as listed
    (``DataspaceConnector.sync``, B3.4c). Runs after other writes in the
    workspace, so it lists the nodes as a publish, unpublish or node delete
    under way leaves them (B6.8)."""
    ws = workspace
    # Under the write lock: loading may start a connector, which writes
    # its status and syncs its offers (B6.8).
    _load_dataspaces(workspace=ws)
    # One change of this dataspace at a time (startup retries too, BE-21).
    _get_dataspace_node_or_404(uri, ws)  # no lock is kept for unknown URIs
    with dataspace_lock(ws.uri, uri):
        ds_node = _get_dataspace_node_or_404(uri, ws)
        try:
            _key = _connector_key(ws.uri, str(ds_node.uri))
            connector = dataspace_connectors.get(_key)
            if connector is None:
                connector = update_dataspace_node(
                    ds_node,
                    replace=False,
                    username=ws.user.username,
                    kg_connector=ws.kg,
                )
            if connector is None:
                raise HTTPException(
                    status_code=400, detail="Dataspace connector is not active"
                )
            return connector.sync(ds_node)
        except HTTPException:
            raise
        except Exception as e:
            raise api_error(e, "syncing dataspace")


@app.get("/dataspace/catalog", tags=["Dataspace"])
def get_dataspace_catalog(
    uri: str,
    ws: RequestWorkspace = Depends(_load_dataspaces),
) -> list:
    """Return the assets this dataspace node has registered in the EDC.

    Assets published by other SINDIT dataspace nodes sharing the same EDC are
    left out. The callback key in each asset's data address (``authCode``,
    ``authKey``) is removed: only the EDC data plane needs it.
    """
    ds_node = _get_dataspace_node_or_404(uri, ws)
    _key = _connector_key(ws.uri, str(ds_node.uri))
    connector = dataspace_connectors.get(_key)
    if connector is None:
        connector = update_dataspace_node(
            ds_node,
            replace=False,
            username=ws.user.username,
            kg_connector=ws.kg,
        )
    if connector is None:
        raise HTTPException(status_code=400, detail="Dataspace connector is not active")
    try:
        assets = connector.client.list_assets()
        return [
            redact_asset_secrets(a)
            for a in assets
            if asset_belongs_to(a, connector.uri, connector.sindit_workspace_uri)
        ]
    except Exception as e:
        raise api_error(e, "listing catalog")


@app.get("/dataspace/node", tags=["Dataspace"])
def dataspace_node_callback(
    dataspace_uri: str,
    node_uri: str,
    depth: int = Query(
        1,
        deprecated=True,
        description="Ignored: published nodes are served at a fixed depth.",
    ),
    workspace_uri: str | None = None,
    x_api_key: str = Header(None, alias="X-Api-Key"),
) -> Any:
    """Dedicated callback endpoint for the EDC data plane.

    The EDC data plane calls this endpoint when a consumer pulls data for a
    SINDIT-published asset. Authentication is via a static ``X-Api-Key``
    header whose value is stored in the SINDIT vault at the path given by
    ``sinditCallbackKeyPath`` on the :class:`DataspaceManagement` node.

    Only nodes in the dataspace's published list (``dataspaceAssets``) of a
    class a dataspace offers (``PUBLISHABLE_CLASSES``) are served, at a fixed
    depth (``CALLBACK_NODE_DEPTH``); any other node, a node after it is
    unpublished, a listed node of another class (listed before B8.3) and a
    listed node that no longer exists get 404;
    a failed knowledge-graph query gets 503. ``depth`` (which published
    assets still send) stays accepted but is ignored and deprecated. The node
    is read from the dataspace's own workspace without changing the graph
    that user requests use.

    ``workspace_uri`` is required for reliable multi-workspace disambiguation:
    X-Api-Key is user-defined and therefore not guaranteed to be unique across
    workspaces. Without it (older offers), a dataspace URI that several
    workspaces run is resolved by the key, and gets 404 if the key does not
    single one out. A callback that arrives while the backend is still
    starting its workspace's dataspaces waits for that (BE-21).
    """
    workspace_uri = workspace_uri or None
    # Not running yet, or named without a workspace (another workspace still
    # starting may run the same dataspace URI): wait for the startup's first
    # attempt (BE-21), and answer 503 if it has not ended.
    if workspace_uri is None or not dataspace_connectors.get(
        _connector_key(workspace_uri, dataspace_uri)
    ):
        if _startup.waiting(workspace_uri):
            _startup.wait_for(workspace_uri, CALLBACK_STARTUP_WAIT)
            if _startup.waiting(workspace_uri):
                raise _starting()
    connector = _callback_connector(dataspace_uri, workspace_uri, x_api_key)
    if connector is None:
        raise HTTPException(
            status_code=404,
            detail=f"Dataspace {dataspace_uri!r} not found or not active",
        )

    try:
        valid = connector.validate_callback_key(x_api_key)
    except ValueError as e:
        log_error(
            "Callback key validation error for %s",
            e,
            node_ref(dataspace_uri),
            level=logging.WARNING,
        )
        # Not told to the unauthenticated caller (BE-32).
        raise HTTPException(
            status_code=503, detail="The dataspace callback is not configured"
        )

    if not valid:
        raise HTTPException(status_code=401, detail="Invalid or missing X-Api-Key")

    not_found = HTTPException(status_code=404, detail=f"Node {node_uri!r} not found")
    # The dataspace connector's own connector, bound to its workspace since it
    # was built; no user request's graph is involved (BE-01, BE-05).
    workspace_kg = connector.kg_connector
    if workspace_kg is None:
        raise not_found
    if node_uri not in _published_node_uris(workspace_kg, connector.uri):
        raise not_found
    node = _load_or_none(
        lambda: workspace_kg.load_node_by_uri(node_uri, depth=CALLBACK_NODE_DEPTH),
        f"node {node_ref(node_uri)}",
    )
    # A node listed before only these classes were published (B8.3).
    if node is None or not is_publishable(node):
        raise not_found
    return node


def _management_lock(ws: RequestWorkspace, payload: DataspaceManagement):
    """The lock of the dataspace a management request saves (none for a node
    without a URI yet: no other change can refer to it)."""
    if not payload.uri:
        return contextlib.nullcontext()
    return dataspace_lock(ws.uri, str(payload.uri))


def _starting() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Dataspaces are still starting; try again",
        headers={"Retry-After": "30"},
    )


def _callback_connector(dataspace_uri: str, workspace_uri: str | None, key: str | None):
    """The running connector a callback is for. Without ``workspace_uri``
    (older offers), the dataspace URI alone; if several workspaces run a
    dataspace with that URI, only the one whose callback key is ``key`` is
    chosen, and none if that is not exactly one: registration order never
    decides. While a workspace may have that dataspace without running it
    (not listed, or not started), it raises 503 instead (BE-21)."""
    if workspace_uri:
        return dataspace_connectors.get(_connector_key(workspace_uri, dataspace_uri))
    matches = legacy_callback_candidates(dataspace_uri)
    if matches is None:
        raise _starting()
    if len(matches) <= 1:
        return matches[0] if matches else None
    keyed = []
    for connector in matches:
        try:
            if connector.validate_callback_key(key):
                keyed.append(connector)
        except ValueError:
            continue
    return keyed[0] if len(keyed) == 1 else None


# Loading a node that is not in the graph raises one of these (the RDF model
# cannot find its class, or the result has no entry for it).
_NODE_ABSENT_ERRORS = (ValueError, KeyError)


def _load_or_none(load, what: str):
    """Run ``load``; ``None`` if the node is absent, 503 (without internal
    detail) if the knowledge graph query fails otherwise."""
    try:
        return load()
    except _NODE_ABSENT_ERRORS:
        return None
    except Exception as e:  # noqa: BLE001
        log_error("Dataspace callback could not read %s", e, what)
        raise HTTPException(status_code=503, detail="Knowledge graph unavailable")


def _published_node_uris(workspace_kg, dataspace_uri: str) -> set[str]:
    """URIs in the dataspace's published list, read from its workspace now
    (not cached), so unpublishing takes effect at once. Empty if the
    dataspace node is absent."""
    ds_node = _load_or_none(
        lambda: workspace_kg.get_dataspace_node_by_uri(dataspace_uri),
        f"the published list of {node_ref(dataspace_uri)}",
    )
    if not isinstance(ds_node, DataspaceManagement):
        return set()
    return set(_extract_node_uris(ds_node.dataspaceAssets))


def _nodes_to_publish(ws: RequestWorkspace, node_uris: list[str]):
    """The nodes of ``node_uris`` in the caller's workspace, by URI (each
    once), and the reason for each URI that is not one (BE-63). A failed
    knowledge graph query raises."""
    nodes: dict = {}
    failed: dict[str, str] = {}
    for node_uri in node_uris:
        if node_uri in nodes or node_uri in failed:
            continue
        try:
            sparql_iri(node_uri)
        except InvalidSparqlValue:
            failed[node_uri] = "invalid URI"
            continue
        try:
            node = ws.kg.load_node_by_uri(node_uri)
        except NodeNotFound:
            failed[node_uri] = "not found"
            continue
        except _NODE_ABSENT_ERRORS:
            # Stored, but of a class the node model cannot load.
            failed[node_uri] = NOT_PUBLISHABLE
            continue
        if node is None:
            failed[node_uri] = "not found"
        elif not is_publishable(node):
            # Loaded, but not an asset or property: never offered (B8.3).
            failed[node_uri] = NOT_PUBLISHABLE
        else:
            nodes[node_uri] = node
    return nodes, failed


def _withdraw(ws: RequestWorkspace, dataspace_uri: str, connector, node_uris):
    """Withdraw the offers of ``node_uris`` again; if that fails, have the
    dataspace synced again (it removes offers of nodes it does not list)."""
    if connector.withdraw_offers(node_uris):
        reconcile_dataspace(ws.uri, dataspace_uri)


def _list_published(ws: RequestWorkspace, ds_node, published, connector):
    """Add the URIs just ``published`` to the published list of ``ds_node``
    (read after its connector was started, before publishing). If saving
    raises, the stored list is read again: URIs it does not list have their
    offers withdrawn (they would not be served) and the error is raised; if
    it cannot be read, the dataspace is synced again later."""
    dataspace_uri = str(ds_node.uri)
    listed = list(ds_node.dataspaceAssets or [])
    listed_uris = set(_extract_node_uris(listed))
    added = [u for u in published if u not in listed_uris]
    if not added:
        return
    try:
        # Only the members added: the rest of the node is left as stored
        # when the update runs (BE-23).
        ws.kg.add_node_values(
            DataspaceManagement(
                uri=ds_node.uri,
                dataspaceAssets=[URIRefNode(uri=u) for u in added],
            ),
            ["dataspaceAssets"],
        )
    except Exception as e:
        try:
            stored = ws.kg.get_dataspace_node_by_uri(dataspace_uri)
            now_listed = set(_extract_node_uris(stored.dataspaceAssets))
        except Exception:  # noqa: BLE001
            reconcile_dataspace(ws.uri, dataspace_uri)
            raise e
        if all(u in now_listed for u in added):
            log_error(
                "Dataspace %s: saving its published list raised, but it was saved",
                e,
                node_ref(dataspace_uri),
                level=logging.WARNING,
            )
            return
        _withdraw(
            ws, dataspace_uri, connector, [u for u in added if u not in now_listed]
        )
        raise
