from typing import Union, List
from fastapi import HTTPException, Depends, Query
from sindit.api.authentication_endpoints import (
    RequestWorkspace,
    User,
    get_current_active_user,
    get_request_workspace,
)
from sindit.api.create_only import Overwrite, node_exists_error
from sindit.api.errors import api_error
from sindit.api.paging import Depth, Limit
from sindit.api import shutdown
from sindit.api.workspace_writes import one_write_per_workspace
from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.ai_inference.setup_ai_inference import (
    remove_deployment_invoker,
    remove_inference_property_node,
    update_deployment_invoker,
    update_inference_property_node,
)
from sindit.connectors.setup_connectors import (
    remove_connection_node,
    remove_property_node,
    update_connection_node,
    update_property_node,
)
from sindit.dataspace.setup_dataspace import (
    dataspaces_listing_nodes,
    unpublish_node_from_dataspaces,
)

from sindit.knowledge_graph.graph_model import (
    SINDITKG,
    AbstractAsset,
    AbstractAssetProperty,
    Connection,
    DatabaseProperty,
    File,
    S3ObjectProperty,
    StreamingProperty,
    TimeseriesProperty,
    PropertyCollection,
)
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.knowledge_graph.ai_inference_model import AIInferenceProperty
from sindit.knowledge_graph.kg_connector import NodeExists, SINDITKGConnector
from sindit.api.advanced_search_params import reject_filtering_condition
from sindit.knowledge_graph.sparql_values import SearchOperator
from sindit.connectors.streaming_path import (
    InvalidStreamingPath,
    check_streaming_paths,
)
from sindit.util.outbound import check_configured
from sindit.util.runtime_registry import registry_key

from sindit.api.api import app

# Every node class the loaders build (``NodeURIClassMapping``, with the AI
# classes): the answer of a route that returns nodes of any class. A class
# missing here makes such a route fail when it finds one (BE-22).
AnyNode = Union[
    AIModelDeployment,
    AIInferenceProperty,
    AbstractAsset,
    SINDITKG,
    Connection,
    AbstractAssetProperty,
    DatabaseProperty,
    StreamingProperty,
    TimeseriesProperty,
    File,
    S3ObjectProperty,
    PropertyCollection,
]


@app.get("/kg/node_types", tags=["Knowledge Graph"])
def get_all_node_types(
    current_user: User = Depends(get_current_active_user),
) -> list:
    """
    Get all node types.
    """
    try:
        return sindit_kg_connector.get_node_types()
    except Exception as e:
        raise api_error(e, "getting node types")


@app.get(
    "/kg/node",
    tags=["Knowledge Graph"],
    response_model_exclude_none=True,
    response_model=AnyNode,
)
def get_node_by_uri(
    node_uri: str,
    depth: Depth = 1,
    workspace: RequestWorkspace = Depends(get_request_workspace),
):
    """
    Get a node from the knowledge graph by its URI.
    """
    try:
        # The caller's workspace, whatever other requests do (BE-01).
        return workspace.kg.load_node_by_uri(node_uri, depth=depth)
    except Exception as e:
        raise api_error(e, "getting node")


@app.get(
    "/kg/nodes_by_type",
    tags=["Knowledge Graph"],
    response_model_exclude_none=True,
    response_model=List[AnyNode],
)
def get_nodes_by_type(
    type_uri: str,
    depth: Depth = 1,
    workspace: RequestWorkspace = Depends(get_request_workspace),
    skip: int = 0,
    limit: Limit = 10,
):
    """
    Get a node from the knowledge graph by its type.
    To get type uri, use the `/kg/node_types` endpoint.
    """
    try:
        return workspace.kg.load_nodes_by_class(
            type_uri, depth=depth, skip=skip, limit=limit
        )
    except Exception as e:
        raise api_error(e, "getting node")


# get all nodes
@app.get(
    "/kg/nodes",
    tags=["Knowledge Graph"],
    response_model_exclude_none=True,
    response_model=List[AnyNode],
)
def get_all_nodes(
    workspace: RequestWorkspace = Depends(get_request_workspace),
    depth: Depth = 1,
    skip: int = 0,
    limit: Limit = 10,
) -> list:
    """
    Get all nodes from the knowledge graph.
    """
    try:
        return workspace.kg.load_all_nodes(depth=depth, skip=skip, limit=limit)
    except Exception as e:
        raise api_error(e, "getting all nodes")


@app.delete("/kg/node", tags=["Knowledge Graph"])
@one_write_per_workspace
def delete_node(
    node_uri: str, workspace: RequestWorkspace = Depends(get_request_workspace)
) -> dict:
    """
    Delete a node from the knowledge graph by its URI.

    An asset or a property collection is deleted with the properties it
    lists, directly or through inline collections, that no other node of the
    workspace refers to (another asset or collection, a relationship, an AI
    inference property reading it), each of them as if it were deleted on
    its own, and with the inline collections nothing else refers to. A
    property another node refers to stays.
    """
    try:
        node = workspace.kg.load_node_by_uri(node_uri)
        # What it owns (BE-72, decision 10), deleted with it in one update.
        owned = (
            workspace.kg.properties_owned_by(node)
            if isinstance(node, (AbstractAsset, PropertyCollection))
            else None
        )
        doomed = [(str(p.uri), p) for p in owned.properties] if owned else []
        doomed.append((node_uri, node))
        # The caller's dataspaces that publish each (BE-14), read before any
        # delete removes them from their lists; if a read fails, nothing is
        # deleted.
        publishing = dataspaces_listing_nodes(
            [
                uri
                for uri, n in doomed
                if isinstance(n, (AbstractAsset, AbstractAssetProperty))
            ],
            kg_connector=workspace.kg,
        )
        # Stop what runs for each in the caller's workspace and unpublish it
        # (best effort, through those dataspaces only) before the graph
        # delete, so a delete that fails, also one applied before its answer
        # was lost, leaves nothing a retry cannot finish; stop them again
        # afterwards, also when it fails, in case a refresh started one.
        try:
            for uri, n in doomed:
                _stop_runtime(uri, n, workspace)
                unpublish_node_from_dataspaces(
                    uri, publishing.get(uri, []), workspace_uri=workspace.uri
                )
            if owned is None:
                result = workspace.kg.delete_node(node_uri)
            else:
                result = workspace.kg.delete_with_owned(node, owned)
        finally:
            _stop_runtimes(doomed, workspace)
        return {"result": result}
    except Exception as e:
        raise api_error(e, "deleting node")


def _stop_runtimes(doomed, workspace: RequestWorkspace) -> None:
    """Stop the runtime of each node, also after one of them failed; the
    first failure is raised then."""
    failure = None
    for uri, node in doomed:
        try:
            _stop_runtime(uri, node, workspace)
        except Exception as e:
            failure = failure or e
    if failure is not None:
        raise failure


def _stop_runtime(node_uri, node, workspace: RequestWorkspace) -> None:
    """Only the runtimes of the caller's workspace (BE-12); AI invokers stop
    with their node (BE-39). A rebuild still owed by ``POST /kg/node`` is
    dropped."""
    _unrefreshed.discard(registry_key(workspace.kg, node_uri))
    if isinstance(node, Connection):
        remove_connection_node(node, kg_connector=workspace.kg)
    elif isinstance(node, AIInferenceProperty):
        remove_inference_property_node(node_uri, kg_connector=workspace.kg)
    elif isinstance(node, AbstractAssetProperty):
        remove_property_node(node, kg_connector=workspace.kg)
    elif isinstance(node, AIModelDeployment):
        remove_deployment_invoker(node_uri, kg_connector=workspace.kg)


# SINDITKG
@app.post("/kg/sindit_kg", tags=["Knowledge Graph"])
@one_write_per_workspace
def create_sindit_kg(
    node: SINDITKG,
    overwrite: Overwrite = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Create or save a SINDITKG node to the knowledge graph.

    If a node is stored under its URI (or under the URI of a node sent
    inside it), nothing is saved and the answer is 409, unless `overwrite`
    is true: then all existing information related to this node is removed
    before the new node is added.

    If you want to update a node without removing all its old information,
    use the update node endpoint instead.
    """
    _check_streaming_paths(node)
    try:
        result = workspace.kg.save_node(node, overwrite=overwrite)
        return {"result": result}

    except NodeExists as e:
        raise node_exists_error(e)
    except Exception as e:
        raise api_error(e, "saving node")


@app.post("/kg/asset", tags=["Knowledge Graph"])
@one_write_per_workspace
def create_asset(
    node: AbstractAsset,
    overwrite: Overwrite = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Create or save an abstract asset node to the knowledge graph.

    If a node is stored under its URI (or under the URI of a node sent
    inside it), nothing is saved and the answer is 409, unless `overwrite`
    is true: then all existing information related to this node is removed
    before the new node is added.

    If you want to update a node without removing all its old information,
    use the update node endpoint instead.
    """
    _check_streaming_paths(node)
    try:
        result = workspace.kg.save_node(node, overwrite=overwrite)
        return {"result": result}
    except NodeExists as e:
        raise node_exists_error(e)
    except Exception as e:
        raise api_error(e, "saving node")


@app.post("/kg/connection", tags=["Knowledge Graph"])
@one_write_per_workspace
def create_connection(
    node: Connection,
    overwrite: Overwrite = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Create or save a connection node to the knowledge graph.

    The connection will be started asynchronously in a background thread.
    The API returns immediately. Check the node's isConnected property
    to see status.

    If a node is stored under its URI (or under the URI of a node sent
    inside it), nothing is saved and the answer is 409, unless `overwrite`
    is true: then all existing information related to this node is removed
    before the new node is added.

    If you want to update a node without removing all its old information,
    use the update node endpoint instead.
    """
    _check_streaming_paths(node)
    try:
        # A host the outbound policy refuses: 422, nothing saved (BE-69).
        _check_connection_host(node.host, [node.type])
        result = workspace.kg.save_node(node, overwrite=overwrite)
        if result:
            # Start connection asynchronously
            # (task tracking handled in setup_connectors)
            connector = update_connection_node(
                node,
                replace=True,
                async_start=True,
                username=workspace.user.username,
                kg_connector=workspace.kg,
            )
            if connector is None:
                # Not created (for example, a secret path that is not in the
                # owner's vault): nothing is starting.
                return {"result": result}
            return {"result": result, "status": "connection_starting"}
        return {"result": result}
    except NodeExists as e:
        raise node_exists_error(e)
    except Exception as e:
        raise api_error(e, "saving connection node")


# AbstractAssetProperty
@app.post("/kg/asset_property", tags=["Knowledge Graph"])
@one_write_per_workspace
def create_asset_property(
    node: AbstractAssetProperty,
    overwrite: Overwrite = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Create or save an abstract asset property node to the knowledge graph.

    If a node is stored under its URI (or under the URI of a node sent
    inside it), nothing is saved and the answer is 409, unless `overwrite`
    is true: then all existing information related to this node is removed
    before the new node is added.

    If you want to update a node without removing all its old information,
    use the update node endpoint instead.
    """
    _check_streaming_paths(node)
    try:
        result = workspace.kg.save_node(node, overwrite=overwrite)
        if result:
            # Update property asynchronously (task tracking handled in setup_connectors)
            update_property_node(
                node,
                replace=True,
                async_start=True,
                username=workspace.user.username,
                kg_connector=workspace.kg,
            )
        return {"result": result}
    except NodeExists as e:
        raise node_exists_error(e)
    except Exception as e:
        raise api_error(e, "saving node")


# DatabaseProperty
@app.post("/kg/database_property", tags=["Knowledge Graph"])
@one_write_per_workspace
def create_database_property(
    node: DatabaseProperty,
    overwrite: Overwrite = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Create or save a database property node to the knowledge graph.

    If a node is stored under its URI (or under the URI of a node sent
    inside it), nothing is saved and the answer is 409, unless `overwrite`
    is true: then all existing information related to this node is removed
    before the new node is added.

    If you want to update a node without removing all its old information,
    use the update node endpoint instead.
    """
    _check_streaming_paths(node)
    try:
        result = workspace.kg.save_node(node, overwrite=overwrite)
        if result:
            # Update property asynchronously (task tracking handled in setup_connectors)
            update_property_node(
                node,
                replace=True,
                async_start=True,
                username=workspace.user.username,
                kg_connector=workspace.kg,
            )
        return {"result": result}
    except NodeExists as e:
        raise node_exists_error(e)
    except Exception as e:
        raise api_error(e, "saving node")


# Connection types whose host is a host name or address, never a URL.
_BARE_HOSTS = frozenset({"mqtt", "postgresql"})


def _check_connection_host(host, types) -> None:
    """Refuse (``DestinationRefused``) a connection's ``host`` that the
    outbound policy refuses, or that is a URL while one of ``types`` takes a
    host name or address only (BE-69)."""
    bare = any(str(kind).lower() in _BARE_HOSTS for kind in types)
    check_configured(host, bare=bare)


def _check_patched_host(node: dict, overwrite: bool, kg: SINDITKGConnector) -> None:
    """For ``POST /kg/node``: refuse a ``host`` of a connection as its
    create route does, with the types it has after the update. Every host
    and type it has then counts, as ``update_node`` leaves them: a key sent
    as ``None`` is cleared; one with a value replaces the stored values, or
    with ``overwrite`` false is added to them (B6.5). A node that is not a
    stored connection has its ``host`` checked as any host; the update
    reports what else is wrong with it."""
    if "host" not in node and "type" not in node:
        return
    uri = node.get("uri")
    stored = None
    if isinstance(uri, str):
        stored = kg.stored_values(uri, ("type", "host"), Connection)
    if stored is None:
        check_configured(node.get("host"))
        return

    def after(key):
        if key not in node:
            return stored[key]
        if node[key] is None:
            return []
        return [node[key]] + ([] if overwrite else stored[key])

    types = after("type")
    for host in after("host"):
        _check_connection_host(host, types)


def _check_streaming_paths(node) -> None:
    """Reject a body with an unusable streamingPath, also in nested nodes (422).

    Runs before anything is written. A missing or null streamingPath is allowed.
    """
    try:
        check_streaming_paths(node)
    except InvalidStreamingPath as e:
        raise HTTPException(status_code=422, detail=str(e))


# StreamingProperty
@app.post("/kg/streaming_property", tags=["Knowledge Graph"])
@one_write_per_workspace
def create_streaming_property(
    node: StreamingProperty,
    overwrite: Overwrite = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Create or save a streaming property node to the knowledge graph.

    If a node is stored under its URI (or under the URI of a node sent
    inside it), nothing is saved and the answer is 409, unless `overwrite`
    is true: then all existing information related to this node is removed
    before the new node is added.

    If you want to update a node without removing all its old information,
    use the update node endpoint instead.
    """
    _check_streaming_paths(node)
    try:
        result = workspace.kg.save_node(node, overwrite=overwrite)
        if result:
            # Update property asynchronously (task tracking handled in
            # setup_connectors). The property writes its values to this
            # workspace, whatever graph later requests select (BE-01).
            update_property_node(
                node,
                replace=True,
                async_start=True,
                username=workspace.user.username,
                kg_connector=workspace.kg,
            )
        return {"result": result}
    except NodeExists as e:
        raise node_exists_error(e)
    except Exception as e:
        raise api_error(e, "saving node")


# TimeseriesProperty
@app.post("/kg/timeseries_property", tags=["Knowledge Graph"])
@one_write_per_workspace
def create_timeseries_property(
    node: TimeseriesProperty,
    overwrite: Overwrite = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Create or save a timeseries property node to the knowledge graph.

    If a node is stored under its URI (or under the URI of a node sent
    inside it), nothing is saved and the answer is 409, unless `overwrite`
    is true: then all existing information related to this node is removed
    before the new node is added.

    If you want to update a node without removing all its old information,
    use the update node endpoint instead.
    """
    _check_streaming_paths(node)
    try:
        result = workspace.kg.save_node(node, overwrite=overwrite)
        if result:
            # Update property asynchronously (task tracking handled in setup_connectors)
            update_property_node(
                node,
                replace=True,
                async_start=True,
                username=workspace.user.username,
                kg_connector=workspace.kg,
            )
        return {"result": result}
    except NodeExists as e:
        raise node_exists_error(e)
    except Exception as e:
        raise api_error(e, "saving node")


# File
@app.post("/kg/file", tags=["Knowledge Graph"], deprecated=True)
@one_write_per_workspace
def create_file(
    node: File,
    overwrite: Overwrite = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Create or save a file node to the knowledge graph.

    If a node is stored under its URI (or under the URI of a node sent
    inside it), nothing is saved and the answer is 409, unless `overwrite`
    is true: then all existing information related to this node is removed
    before the new node is added.

    If you want to update a node without removing all its old information,
    use the update node endpoint instead.

    **Deprecated**: This API is deprecated and may be removed in future versions.
    Use S3ObjectProperty instead.
    """
    _check_streaming_paths(node)
    try:
        result = workspace.kg.save_node(node, overwrite=overwrite)
        if result:
            # Update property asynchronously (task tracking handled in setup_connectors)
            update_property_node(
                node,
                replace=True,
                async_start=True,
                username=workspace.user.username,
                kg_connector=workspace.kg,
            )
        return {"result": result}
    except NodeExists as e:
        raise node_exists_error(e)
    except Exception as e:
        raise api_error(e, "saving node")


# S3 File object
@app.post("/kg/s3_object", tags=["Knowledge Graph"])
@one_write_per_workspace
def create_s3_object(
    node: S3ObjectProperty,
    overwrite: Overwrite = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Create new or add existing S3 object node to the knowledge graph.

    Adding an existing S3 object to the knowledge graph will create
    a download url for the object. Query the node to get the download url.

    Adding a key that does not exist in the S3 bucket will generate
    a json-object that can be used to upload the object.
    Query the node to get the json-object with the upload url.

    If a node is stored under its URI, nothing is saved and the answer is
    409, unless `overwrite` is true: then the stored node is replaced.
    """
    _check_streaming_paths(node)
    try:
        result = workspace.kg.save_node(node, overwrite=overwrite)
        if result:
            # Update property asynchronously (task tracking handled in setup_connectors)
            update_property_node(
                node,
                replace=True,
                async_start=True,
                username=workspace.user.username,
                kg_connector=workspace.kg,
            )
        return {"result": result}
    except NodeExists as e:
        raise node_exists_error(e)
    except Exception as e:
        raise api_error(e, "saving node")


@app.post("/kg/property_collection", tags=["Knowledge Graph"])
@one_write_per_workspace
def create_property_collection(
    node: PropertyCollection,
    overwrite: Overwrite = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Create or save a property collection node to the knowledge graph.

    If a node is stored under its URI (or under the URI of a node sent
    inside it), nothing is saved and the answer is 409, unless `overwrite`
    is true: then all existing information related to this node is removed
    before the new node is added.

    If you want to update a node without removing all its old information,
    use the update node endpoint instead.
    """
    _check_streaming_paths(node)
    try:
        result = workspace.kg.save_node(node, overwrite=overwrite)
        if result:
            # Update all collection properties asynchronously
            # (task tracking handled in setup_connectors)
            # A collection may be created without properties (BE-58).
            for prop in node.collectionProperties or []:
                if isinstance(prop, AbstractAssetProperty):
                    update_property_node(
                        prop,
                        replace=True,
                        async_start=True,
                        username=workspace.user.username,
                        kg_connector=workspace.kg,
                    )
        return {"result": result}
    except NodeExists as e:
        raise node_exists_error(e)
    except Exception as e:
        raise api_error(e, "saving node")


@app.post("/kg/node", tags=["Knowledge Graph"])
@one_write_per_workspace
def update_node(
    node: dict,
    overwrite: bool = True,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Updates a node in the knowledge graph.

    - If `overwrite` is `True`, existing information will be replaced.
    - If `overwrite` is `False`, new information will be added without
      overwriting existing data.

    **Note**: To create new nodes, use the "create node" endpoints instead.

    Changing a setting of a connection, property, AI deployment or AI
    inference property (a stored value of anything but its label,
    descriptions, name, semantic ID, unit, value or status) rebuilds its
    running connector, property or invoker from the stored node, as saving
    it with its create endpoint does.

    **Examples**:

    1. **Overwrite existing properties** (e.g., label and description):

    ```json
    {
        "uri": "http://example.org/node",
        "label": "New label",
        "assetDescription": "New description"
    }
    ```

    2. **Add new properties without overwriting** (e.g., adding a property to an asset):

    ```json
    {
        "uri": "http://example.org/node",
        "assetProperties": [
            {
                "uri": "http://example.org/property"
            }
        ]
    }
    ```
    """
    _check_streaming_paths(node)
    try:
        # A destination the outbound policy refuses: 422, nothing changed
        # (BE-69), as on the create routes: a connection's host with its
        # type, an AI deployment's endpointUrl, a dataspace's endpoint (its
        # connector is not rebuilt by this route).
        _check_patched_host(node, overwrite, workspace.kg)
        check_configured(node.get("endpointUrl"), url=True)
        check_configured(node.get("endpoint"), url=True)
        changed = set()
        result = workspace.kg.update_node(
            node,
            overwrite=overwrite,
            changed_keys=changed,
            # An S3 property's URL is for the object named before: removed
            # in the same update that changes the object (BE-18), until the
            # rebuilt property publishes one (the old object is kept, BE-17).
            clear_when_changed={S3ObjectProperty: (_S3_OBJECT_KEYS, _S3_URL_KEYS)},
        )
        if result:
            _refresh_runtime(node["uri"], changed, workspace)
            return {"result": result}
    except Exception as e:
        raise api_error(e, "updating node")


# Keys whose values no runtime (connector, property or AI invoker) reads when
# it is built: descriptions, and the values and status the runtimes write
# themselves. Changing only these rebuilds nothing.
_DESCRIPTIVE_KEYS = frozenset(
    {
        "label",
        "propertyName",
        "propertyDescription",
        "propertySemanticID",
        "propertyUnit",
        "propertyValue",
        "propertyValueTimestamp",
        "urlMode",
        "connectionDescription",
        "isConnected",
        "deploymentDescription",
        "isActive",
    }
)

# The keys naming an S3 property's object: its URL is for that object only.
_S3_OBJECT_KEYS = frozenset({"bucket", "key", "propertyConnection"})
_S3_URL_KEYS = frozenset({"propertyValue", "propertyValueTimestamp", "urlMode"})


# Nodes (``registry_key``) whose runtime refresh failed after their update
# was stored: the next ``POST /kg/node`` of the node refreshes it, also when
# it changes nothing, so a retry of the same update repairs it.
_unrefreshed: set[tuple[str, str]] = set()


def _refresh_runtime(uri: str, changed: set, workspace: RequestWorkspace) -> None:
    """After ``POST /kg/node`` changed a stored setting (``changed``: keys
    whose values changed) of a connection or property, rebuild its runtime
    in the caller's workspace from the node as stored, as the create
    endpoints do (BE-18); also of an AI deployment or inference property,
    whose invoker is replaced as its create route does (B6.6). Only the
    node named by ``uri`` is refreshed."""
    key = registry_key(workspace.kg, uri)
    if not changed - _DESCRIPTIVE_KEYS and key not in _unrefreshed:
        return
    _unrefreshed.add(key)
    stored = workspace.kg.load_node_by_uri(uri)
    username = workspace.user.username
    if isinstance(stored, AIInferenceProperty):
        update_inference_property_node(
            stored,
            replace=True,
            username=username,
            kg_connector=workspace.kg,
            reload=True,
        )
    elif isinstance(stored, AIModelDeployment):
        update_deployment_invoker(
            stored,
            replace=True,
            username=username,
            kg_connector=workspace.kg,
            reload=True,
        )
    elif isinstance(stored, AbstractAssetProperty):
        update_property_node(
            stored,
            replace=True,
            async_start=True,
            username=username,
            kg_connector=workspace.kg,
            reload=True,
        )
    elif isinstance(stored, Connection):
        update_connection_node(
            stored,
            replace=True,
            async_start=True,
            username=username,
            kg_connector=workspace.kg,
            reload=True,
        )
    _unrefreshed.discard(key)


async def get_streaming_property(
    kg: SINDITKGConnector,
    node_uri: str,
    refresh_rate: int = 5,
):
    """Yield ``node_uri`` from ``kg`` (the requesting workspace's graph, BE-01)
    each time its value timestamp changes, until the client leaves or the
    server shuts down (``api/shutdown.py``: the server waits for the response
    to end before it stops, B11.2)."""
    if refresh_rate < 1:
        refresh_rate = 1

    pre_timestamp = None

    while not shutdown.begun():
        # A GraphDB query blocks: run it in a thread, not on the
        # event loop that serves every other request (BE-24); not waited for
        # once the server shuts down (B11.2).
        node = await shutdown.call_unless_shutting_down(kg.load_node_by_uri, node_uri)
        if node is shutdown.SHUTTING_DOWN:
            return

        cur_timestamp = node.propertyValueTimestamp

        if cur_timestamp != pre_timestamp:
            yield node.model_dump_json(indent=4) + "\n"
            pre_timestamp = cur_timestamp

        if await shutdown.wait_unless_shutting_down(refresh_rate):
            return


# Properties whose value a background runtime updates (BE-61).
_STREAMED_PROPERTIES = (StreamingProperty, TimeseriesProperty, AIInferenceProperty)


@app.get("/kg/stream", tags=["Knowledge Graph"])
def stream_property(
    node_uri: str,
    refresh_rate: int = 5,
    workspace: RequestWorkspace = Depends(get_request_workspace),
):
    """
    Streams updates from a streaming, timeseries or AI inference property node
    in the knowledge graph.

    This endpoint enters an **infinite loop**, continuously checking for updates
    from a specified node (a StreamingProperty, TimeseriesProperty or
    AIInferenceProperty) and
    streaming new data to the client in real time.

    **Important**: The client must handle this continuous stream of data, as the
    loop will not terminate unless the connection is closed by the client, a
    server error occurs or the server shuts down (the response then ends; one
    whose client stops reading is cut a few seconds later). Each new chunk of
    data is sent whenever the node's `propertyValueTimestamp` is updated.

    Parameters:
    - node_uri (str): The URI of the node to stream. Must refer to a
      StreamingProperty, TimeseriesProperty or AIInferenceProperty.
    - refresh_rate (int): The interval in seconds at which the node's state is
      checked for updates. Defaults to 5 seconds, with a minimum refresh rate of
      1 second.

    Response:
    - A JSON stream of updates from the node. Each update is sent as a new chunk
      of JSON data whenever the node's `propertyValueTimestamp` changes.

    Example:
    - To stream updates from a node with a URI of "http://example.org/node", send
      a GET request to:
      `/kg/stream?node_uri=http://example.org/node&refresh_rate=5`
    - Curl example:
       ```
      curl -X 'GET' \
      'http://localhost:9017/kg/stream?node_uri=http://example.org/node' \
      -H 'accept: application/json'
      ```
    """
    try:
        # Perform a pre-check to verify if the node exists
        # and is valid before starting the streaming response.
        node = workspace.kg.load_node_by_uri(node_uri)
        if not isinstance(node, _STREAMED_PROPERTIES):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Node {node_uri} is not a streaming, timeseries or"
                    " AI inference property"
                ),
            )

        # If the pre-check passes, then start the streaming response
        return shutdown.StreamUntilShutdown(
            get_streaming_property(
                kg=workspace.kg, node_uri=node_uri, refresh_rate=refresh_rate
            ),
            media_type="application/json",
        )

    except Exception as e:
        raise api_error(e, "streaming node")


@app.get(
    "/kg/advanced_search_node",
    tags=["Knowledge Graph"],
    response_model_exclude_none=True,
    response_model=List[AnyNode],
)
def advanced_search_node(
    type_uri: str = None,
    attribute: str = None,
    attribute_value: str = Query(
        ..., description="Value to search for; see the endpoint description."
    ),
    is_value_uri: bool = False,
    operator: SearchOperator = None,
    depth: Depth = 1,
    skip: int = 0,
    limit: Limit = 10,
    workspace: RequestWorkspace = Depends(get_request_workspace),
    _no_filtering_condition: None = Depends(reject_filtering_condition),
):
    """
    Advanced search for nodes in the knowledge graph.

    This endpoint allows you to search for nodes based on their type and
    specific attributes. You can filter nodes by their type and one or more
    attributes.

    Parameters:
    - type_uri (str): The type of the node to search for. This is optinal.
    - attribute (str): The attribute name of the node to search for. This is optional
    - attribute_value (str): The value of the attribute to search
      for (required). This can be a string or a URI. Digits (`10`, `7.5`)
      are an integer or decimal number. For another type, write the value
      as a typed literal, for example `"7.847"^^xsd:float`.
    - is_value_uri (bool): If `True`, the `attribute_value` is treated as a URI.
      If `False`, it is treated as a string. Defaults to `False`.
    - operator (str): Optional comparison between the node's value and
      `attribute_value`: `eq`, `ne`, `lt`, `le`, `gt`, `ge` (compare values),
      `contains`, `starts_with`, `ends_with` (compare text). Without an
      operator the value must be exactly `attribute_value`.
      Examples:
      - `attribute_value=10&operator=gt`: values greater than 10.
      - `attribute_value=Temp&operator=contains`: values containing "Temp".
    - filtering_condition: no longer supported, because a free-form SPARQL
      condition cannot be made safe; a request with it is rejected with 422.
      Use `operator` instead.

    Response:
    - A list of nodes that match the specified criteria.
    """
    try:
        return workspace.kg.find_node_by_attribute(
            type_uri=type_uri,
            attribute_uri=attribute,
            attribute_value=attribute_value,
            is_value_uri=is_value_uri,
            operator=operator,
            depth=depth,
            skip=skip,
            limit=limit,
        )
    except Exception as e:
        raise api_error(e, "searching node")
