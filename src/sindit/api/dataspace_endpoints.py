from dataclasses import dataclass
from typing import Any, List

from fastapi import Depends, Header, HTTPException, Query
from pydantic import BaseModel

from sindit.api.api import app
from sindit.api.authentication_endpoints import User, get_current_active_user
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.dataspace.connector_dataspace import _extract_node_uris
from sindit.dataspace.edc_mapping import (
    asset_belongs_to,
    redact_asset_secrets,
    sindit_uri_to_edc_asset_id,
)
from sindit.dataspace.setup_dataspace import (
    _connector_key,
    dataspace_connectors,
    load_dataspaces_for_current_graph,
    remove_dataspace_node,
    update_dataspace_node,
)
from sindit.initialize_authentication import workspaceService
from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.knowledge_graph.dataspace_model import DataspaceManagement
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util.log import logger

# Depth at which the callback serves a published node (the node and its direct
# triples). Fixed: a ``depth`` query parameter is ignored (BE-05).
CALLBACK_NODE_DEPTH = 1


def _caller_workspace_uri(current_user: User) -> str:
    """Graph URI of the caller's current workspace, as the login dependency
    sets it on the KG connector."""
    return str(workspaceService.get_current_workspace(current_user).uri).strip()


@dataclass
class _Workspace:
    """The caller and their workspace. ``kg`` reads and writes that
    workspace's graph only, whatever graph the shared KG connector is set to
    by concurrent requests (BE-01)."""

    user: User
    uri: str
    kg: SINDITKGConnector


def _load_dataspaces(
    current_user: User = Depends(get_current_active_user),
) -> _Workspace:
    """Dependency: the caller's workspace, with its dataspace connectors
    loaded."""
    workspace_kg = sindit_kg_connector.for_graph(_caller_workspace_uri(current_user))
    workspace_uri = workspace_kg.get_graph_uri()
    load_dataspaces_for_current_graph(
        username=current_user.username, workspace_uri=workspace_uri
    )
    return _Workspace(user=current_user, uri=workspace_uri, kg=workspace_kg)


class DataspacePublishRequest(BaseModel):
    node_uris: List[str]


def _get_dataspace_node_or_404(uri: str, ws: _Workspace) -> DataspaceManagement:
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
        raise HTTPException(
            status_code=404,
            detail=f"DataspaceManagement node {uri} not found: {e}",
        )
    if not isinstance(node, DataspaceManagement):
        raise HTTPException(
            status_code=404, detail=f"DataspaceManagement node {uri} not found"
        )
    node.sinditWorkspaceUri = ws.uri
    return node


@app.get("/dataspace/types", tags=["Dataspace"])
async def get_all_dataspace_node_types(
    ws: _Workspace = Depends(_load_dataspaces),
) -> list:
    """
    Get all dataspace node types.
    """
    try:
        return ws.kg.get_all_dataspace_node_types()
    except Exception as e:
        logger.error(f"Error getting dataspace node types: {e}")
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/dataspace", tags=["Dataspace"])
async def get_all_dataspace_nodes(
    ws: _Workspace = Depends(_load_dataspaces),
    skip: int = 0,
    limit: int = 10,
) -> List[DataspaceManagement]:
    """
    Get all dataspace nodes.
    """
    try:
        return ws.kg.get_all_dataspace_nodes(skip=skip, limit=limit)
    except Exception as e:
        logger.error(f"Error getting dataspace nodes: {e}")
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/dataspace/management", tags=["Dataspace"])
async def create_dataspace_management(
    payload: DataspaceManagement,
    ws: _Workspace = Depends(_load_dataspaces),
) -> dict:
    """Create or update a DataspaceManagement node and (re)start its connector.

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
        # Preserve system-managed fields from the existing node (if any).
        # dataspaceAssets is managed via /dataspace/publish endpoints only.
        # isActive is managed via /dataspace/test_connection only.
        existing: DataspaceManagement | None = None
        if payload.uri:
            try:
                existing = ws.kg.get_dataspace_node_by_uri(str(payload.uri))
            except Exception:
                existing = None
        if isinstance(existing, DataspaceManagement):
            payload.isActive = existing.isActive
            payload.dataspaceAssets = existing.dataspaceAssets
        else:
            payload.isActive = None
            payload.dataspaceAssets = None
        # Workspace URI: always the caller's own workspace (BE-04).
        if payload.sinditWorkspaceUri and (
            str(payload.sinditWorkspaceUri).strip() != ws.uri
        ):
            logger.info(
                "Ignoring client sinditWorkspaceUri for dataspace %s; "
                "using the caller's workspace",
                payload.uri,
            )
        payload.sinditWorkspaceUri = ws.uri
        result = ws.kg.save_node(payload)
        if result:
            # Always (re)start the connector; isActive is a system-maintained
            # status reflecting EDC reachability, not user intent.
            update_dataspace_node(payload, replace=True, username=ws.user.username)
        return {"result": result}
    except Exception as e:
        logger.error(f"Error creating dataspace management node: {e}")
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/dataspace/management", tags=["Dataspace"])
async def delete_dataspace_management(
    uri: str,
    ws: _Workspace = Depends(_load_dataspaces),
) -> dict:
    """Delete a DataspaceManagement node.

    The deletion is done in three steps so resources don't dangle:

    1. Best-effort: clean up every SINDIT-published asset and contract
       definition currently registered in the corresponding EDC that this
       dataspace node published. Asset ids derive from the node URI alone,
       so another workspace's dataspace on the same EDC may own the offer
       for the same URI; such offers are left alone.
    2. Stop and forget the in-process ``DataspaceConnector``.
    3. Delete the ``DataspaceManagement`` node from the knowledge graph.

    EDC errors during step 1 are logged and ignored so the user can always
    remove a stale dataspace, even if its EDC is unreachable.
    """
    ds_node = _get_dataspace_node_or_404(uri, ws)
    node_uri = str(ds_node.uri)

    # 1) Best-effort: drop every asset/contract we ever published to this EDC.
    connector = dataspace_connectors.get(_connector_key(ws.uri, node_uri))
    if connector is not None:
        try:
            owned = {
                a.get("@id")
                for a in connector.client.list_assets()
                if asset_belongs_to(a, connector.uri, connector.sindit_workspace_uri)
            }
            for item in ds_node.dataspaceAssets or []:
                item_uri = str(getattr(item, "uri", item))
                if not item_uri or sindit_uri_to_edc_asset_id(item_uri) not in owned:
                    continue
                try:
                    connector.unpublish_node(item_uri)
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "Could not unpublish %s from %s during delete: %s",
                        item_uri,
                        node_uri,
                        e,
                    )
        except Exception as e:  # noqa: BLE001
            logger.warning("Catalog cleanup for dataspace %s failed: %s", node_uri, e)

    # 2) Stop the in-process connector and remove it from the registry.
    remove_dataspace_node(node_uri, workspace_uri=ws.uri)

    # 3) Delete the KG node.
    try:
        result = ws.kg.delete_node(node_uri)
    except Exception as e:
        logger.error(f"Error deleting dataspace node {node_uri}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return {"result": result}


@app.post("/dataspace/test_connection", tags=["Dataspace"])
async def test_dataspace_connection(
    uri: str,
    ws: _Workspace = Depends(_load_dataspaces),
) -> dict:
    """Health-check the EDC Management API and persist the result onto isActive."""
    node = _get_dataspace_node_or_404(uri, ws)
    try:
        connector = dataspace_connectors.get(_connector_key(ws.uri, str(node.uri)))
        if connector is None:
            connector = update_dataspace_node(node, replace=False)
        if connector is None:
            return {"healthy": False, "reason": "connector not started"}
        healthy = connector.client.health_check()
        connector.update_connection_status(healthy)
        return {"healthy": healthy}
    except Exception as e:
        logger.error(f"Error testing dataspace {uri}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/dataspace/publish", tags=["Dataspace"])
async def publish_nodes_to_dataspace(
    uri: str,
    payload: DataspacePublishRequest,
    ws: _Workspace = Depends(_load_dataspaces),
) -> dict:
    """Add nodes to ``dataspaceAssets`` and push them to the EDC.

    The list is mutated and persisted *before* the EDC is contacted so a
    later call can sync the catalog from the KG, then we either reuse an
    existing connector or build a new one. ``update_dataspace_node`` runs
    an initial ``connector.sync(node)`` for freshly built connectors, which
    already publishes everything in ``dataspaceAssets``; we avoid
    re-publishing in that case to keep the response time predictable.
    """
    ds_node = _get_dataspace_node_or_404(uri, ws)
    try:
        existing = list(ds_node.dataspaceAssets or [])
        existing_uris = {
            str(getattr(item, "uri", item)) for item in existing if item is not None
        }
        for node_uri in payload.node_uris:
            if node_uri not in existing_uris:
                existing.append(URIRefNode(uri=node_uri))
                existing_uris.add(node_uri)
        ds_node.dataspaceAssets = existing
        ws.kg.save_node(ds_node)

        _key = _connector_key(ws.uri, str(ds_node.uri))
        connector = dataspace_connectors.get(_key)
        connector_was_built_now = False
        if connector is None:
            connector = update_dataspace_node(ds_node, replace=False)
            connector_was_built_now = connector is not None

        published: list[str] = []
        if connector is not None and not connector_was_built_now:
            # Existing connector: explicitly publish the requested nodes.
            # For a freshly built connector update_dataspace_node has
            # already called connector.sync(ds_node), which iterates
            # dataspaceAssets and publishes them; doing it again here would
            # just be a no-op upsert.
            for node_uri in payload.node_uris:
                node = ws.kg.load_node_by_uri(node_uri)
                if node is None:
                    logger.warning("Node %s not found, skipping publish", node_uri)
                    continue
                connector.publish_node(node)
                published.append(node_uri)
        elif connector_was_built_now:
            published = list(payload.node_uris)
        return {"requested": payload.node_uris, "published": published}
    except Exception as e:
        logger.error(f"Error publishing to dataspace {uri}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/dataspace/publish", tags=["Dataspace"])
async def unpublish_nodes_from_dataspace(
    uri: str,
    payload: DataspacePublishRequest,
    ws: _Workspace = Depends(_load_dataspaces),
) -> dict:
    """Remove nodes from ``dataspaceAssets`` and unpublish from EDC."""
    ds_node = _get_dataspace_node_or_404(uri, ws)
    try:
        remove_set = {str(u) for u in payload.node_uris}
        ds_node.dataspaceAssets = [
            item
            for item in (ds_node.dataspaceAssets or [])
            if str(getattr(item, "uri", item)) not in remove_set
        ]
        ws.kg.save_node(ds_node)

        _key = _connector_key(ws.uri, str(ds_node.uri))
        connector = dataspace_connectors.get(_key)
        unpublished: list[str] = []
        if connector is not None:
            for node_uri in payload.node_uris:
                if connector.unpublish_node(node_uri):
                    unpublished.append(node_uri)
        return {"requested": payload.node_uris, "unpublished": unpublished}
    except Exception as e:
        logger.error(f"Error unpublishing from dataspace {uri}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/dataspace/sync", tags=["Dataspace"])
async def sync_dataspace(
    uri: str,
    ws: _Workspace = Depends(_load_dataspaces),
) -> dict:
    """Reconcile the EDC catalog with this dataspace's ``dataspaceAssets``."""
    ds_node = _get_dataspace_node_or_404(uri, ws)
    try:
        _key = _connector_key(ws.uri, str(ds_node.uri))
        connector = dataspace_connectors.get(_key)
        if connector is None:
            connector = update_dataspace_node(ds_node, replace=False)
        if connector is None:
            raise HTTPException(
                status_code=400, detail="Dataspace connector is not active"
            )
        return connector.sync(ds_node)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error syncing dataspace {uri}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/dataspace/catalog", tags=["Dataspace"])
async def get_dataspace_catalog(
    uri: str,
    ws: _Workspace = Depends(_load_dataspaces),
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
        connector = update_dataspace_node(ds_node, replace=False)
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
        logger.error(f"Error listing catalog for {uri}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/dataspace/node", tags=["Dataspace"])
async def dataspace_node_callback(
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

    Only nodes in the dataspace's published list (``dataspaceAssets``) are
    served, at a fixed depth (``CALLBACK_NODE_DEPTH``); any other node, a node
    after it is unpublished and a listed node that no longer exists get 404;
    a failed knowledge-graph query gets 503. ``depth`` (which published
    assets still send) stays accepted but is ignored and deprecated. The node
    is read from the dataspace's own workspace without changing the graph
    that user requests use.

    ``workspace_uri`` is required for reliable multi-workspace disambiguation:
    X-Api-Key is user-defined and therefore not guaranteed to be unique across
    workspaces, so it cannot be used as the sole lookup key.
    """
    if workspace_uri:
        key = _connector_key(workspace_uri, dataspace_uri)
        connector = dataspace_connectors.get(key)
    else:
        # No workspace supplied — fall back to scanning by dataspace URI.
        # Works for single-workspace deployments and is kept for compatibility.
        connector = next(
            (
                c
                for k, c in dataspace_connectors.items()
                if k.endswith(f"::{dataspace_uri}")
            ),
            None,
        )
    if connector is None:
        raise HTTPException(
            status_code=404,
            detail=f"Dataspace {dataspace_uri!r} not found or not active",
        )

    try:
        valid = connector.validate_callback_key(x_api_key)
    except ValueError as e:
        logger.warning("Callback key validation error for %s: %s", dataspace_uri, e)
        raise HTTPException(status_code=503, detail=str(e))

    if not valid:
        raise HTTPException(status_code=401, detail="Invalid or missing X-Api-Key")

    not_found = HTTPException(status_code=404, detail=f"Node {node_uri!r} not found")
    workspace_kg = sindit_kg_connector.for_graph(connector.sindit_workspace_uri)
    if node_uri not in _published_node_uris(workspace_kg, connector.uri):
        raise not_found
    node = _load_or_none(
        lambda: workspace_kg.load_node_by_uri(node_uri, depth=CALLBACK_NODE_DEPTH),
        f"node {node_uri}",
    )
    if node is None:
        raise not_found
    return node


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
        logger.error("Dataspace callback could not read %s: %s", what, e)
        raise HTTPException(status_code=503, detail="Knowledge graph unavailable")


def _published_node_uris(workspace_kg, dataspace_uri: str) -> set[str]:
    """URIs in the dataspace's published list, read from its workspace now
    (not cached), so unpublishing takes effect at once. Empty if the
    dataspace node is absent."""
    ds_node = _load_or_none(
        lambda: workspace_kg.get_dataspace_node_by_uri(dataspace_uri),
        f"the published list of {dataspace_uri}",
    )
    if not isinstance(ds_node, DataspaceManagement):
        return set()
    return set(_extract_node_uris(ds_node.dataspaceAssets))
