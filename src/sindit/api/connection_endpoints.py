from sindit.connectors.setup_connectors import (
    allow_connector_starts,
    collect_queued_work,
    initialize_connections_and_properties,
    plan_startup_loading,
    refresh_connection,
    refresh_property,
    start_all_connections,
    startup_loading,
    stop_all_connectors,
    when_all_ended,
)
from sindit.initialize_authentication import workspaceService
from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.knowledge_graph.graph_model import AbstractAssetProperty, Connection
from sindit.knowledge_graph.sparql_values import InvalidSparqlValue

from sindit.util.log import log_error, logger, node_ref
from sindit.api.api import app
from sindit.api.authentication_endpoints import (
    RequestWorkspace,
    get_request_workspace,
)
from fastapi import Depends, BackgroundTasks, HTTPException
from fastapi.concurrency import run_in_threadpool
import asyncio
import threading

# The refreshes running, one per caller and workspace: (username, workspace
# graph URI). A refresh makes only another refresh of the same caller in the
# same workspace wait (409); other users and workspaces are not affected
# (BE-57).
_refreshes_running: set[tuple[str, str]] = set()
_refresh_lock = threading.Lock()


# Set to stop the startup loading of the current app start (B7.1).
_startup_stop = threading.Event()


def _start_connections_at_startup() -> None:
    """Start the connections and properties of every stored workspace when
    the app starts, so their values update after a restart before the owner
    signs in (B7.1).

    The workspaces are read here (refused accounts left out); their
    connections are loaded in the background (``start_all_connections``: a
    few workspaces at a time, each bound to its workspace graph, secrets from
    its owner's vault), so startup does not wait for GraphDB, the vault or a
    broker. One that fails is logged and left to the refresh routes. A
    refresh of a workspace whose startup loading runs waits for it.
    """
    global _startup_stop
    _startup_stop.set()  # an earlier app start's loading, if any
    allow_connector_starts()  # stopped by an earlier app's shutdown, if any
    _startup_stop = stop = threading.Event()
    workspaces = []
    try:
        stored = workspaceService.stored_workspaces()
    except Exception as e:  # noqa: BLE001
        log_error("Connections not started at startup", e)
        stored = []
    for username, workspace_uri in stored:
        try:
            kg = sindit_kg_connector.for_graph(workspace_uri.strip())
        except Exception as e:  # noqa: BLE001
            log_error("Connections of a stored workspace not started", e)
            continue
        workspaces.append((username, kg))
    loads = plan_startup_loading(kg.get_graph_uri() for _, kg in workspaces)
    threading.Thread(
        target=start_all_connections,
        args=(workspaces,),
        kwargs={"stop": stop, "loads": loads},
        name="connection-startup",
        daemon=True,
    ).start()
    logger.info("Starting the connections of %d workspace(s)", len(workspaces))


def _stop_startup_loading() -> None:
    _startup_stop.set()


async def _stop_connectors() -> None:
    """Stop the running connectors at shutdown, after the startup loading
    (B7.3), in a worker thread: a stop waits for the value its connector is
    writing."""
    await run_in_threadpool(stop_all_connectors)


# Starlette 1.x has no app-level event handlers; FastAPI keeps them on its router.
app.router.add_event_handler("startup", _start_connections_at_startup)
app.router.add_event_handler("shutdown", _stop_startup_loading)
app.router.add_event_handler("shutdown", _stop_connectors)


def _refresh_key(workspace: RequestWorkspace) -> tuple[str, str]:
    return (workspace.user.username, workspace.uri)


def _begin_refresh(workspace: RequestWorkspace, detail: str) -> tuple[str, str]:
    """Mark a refresh of the caller in their workspace as running, or answer
    409 if one is running already."""
    key = _refresh_key(workspace)
    with _refresh_lock:
        if key in _refreshes_running:
            raise HTTPException(status_code=409, detail=detail)
        _refreshes_running.add(key)
    return key


def reserve_refreshes(username: str, graph_uri: str) -> bool:
    """Count a refresh of ``username`` in workspace ``graph_uri`` as running
    while the workspace is deleted (B10.1), so none starts meanwhile; False
    (nothing reserved) if one runs. Ended by :func:`end_reserved_refreshes`."""
    key = (username, graph_uri)
    with _refresh_lock:
        if key in _refreshes_running:
            return False
        _refreshes_running.add(key)
    return True


def end_reserved_refreshes(username: str, graph_uri: str) -> None:
    with _refresh_lock:
        _refreshes_running.discard((username, graph_uri))


def _collecting(collected: list, refresh) -> None:
    with collect_queued_work(collected):
        refresh()


def _refresh_task(key: tuple[str, str], name: str, refresh, graph_uri: str):
    """The background task running ``refresh`` in workspace ``graph_uri``:
    the refresh counts as running until the work it queued or relies on has
    ended (connection starts with their handshake, property updates), so a
    client polling the status then reads their outcome (X-05). While the
    startup loading of the workspace runs, it waits for it first (on the
    event loop), so it does not start the same connections again (B7.1)."""

    def ended():
        logger.info(f"{name} completed")
        with _refresh_lock:
            _refreshes_running.discard(key)

    async def run():
        queued = []
        try:
            loading = startup_loading(graph_uri)
            if loading is not None and not loading.done():
                logger.info(f"{name} waits for the startup loading")
                # Shielded: a refresh that stops waiting leaves it to the loader.
                await asyncio.shield(asyncio.wrap_future(loading))
            logger.info(f"Starting {name}")
            await run_in_threadpool(_collecting, queued, refresh)
        except Exception as e:
            log_error("Error in %s", e, name)
        finally:
            when_all_ended(queued, ended)

    return run


def _require_node(workspace: RequestWorkspace, uri: str, node_class, detail: str):
    """Answer 404 unless ``uri`` is a ``node_class`` node in the caller's
    workspace: checked before the refresh is queued (X-05). A GraphDB error
    is not a missing node and reaches the caller as an error."""
    try:
        node = workspace.kg.load_node_by_uri(uri)
    except InvalidSparqlValue:
        raise  # not a valid IRI: 422 (BE-32)
    except ValueError:
        # Not stored, or of no known class.
        node = None
    if not isinstance(node, node_class):
        raise HTTPException(status_code=404, detail=detail)


@app.post(
    "/connections/refresh",
    tags=["Connection"],
    responses={
        200: {
            "description": "Successful response",
            "content": {
                "application/json": {
                    "example": {
                        "message": ("Connections and properties refresh started"),
                        "status": "running",
                    }
                }
            },
        },
        409: {
            "description": (
                "A refresh of the caller in the current workspace is running"
            ),
            "content": {
                "application/json": {
                    "example": {"detail": "Refresh is already running"}
                }
            },
        },
    },
)
async def refresh_connections_and_properties(
    replace: bool = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
    background_tasks: BackgroundTasks = BackgroundTasks(),
):
    """
    Refresh all connections and properties of the caller's current
    workspace in the background.

    This endpoint starts the refresh process asynchronously and returns
    immediately. One refresh (this or a single connection or property) runs
    at a time per user and workspace; another answers 409. Poll
    `GET /connections/refresh/status` until it is idle, then read the nodes
    again (`isConnected` of a connection).

    Parameters:
    - replace: If True, existing connections will be stopped and restarted.
               If False (default), existing connections are kept running and
               only new connections/properties are initialized.
    """
    key = _begin_refresh(
        workspace,
        "Refresh is already running. Please wait for it to complete.",
    )

    def refresh():
        initialize_connections_and_properties(
            replace=replace,
            async_start=True,
            username=workspace.user.username,
            kg_connector=workspace.kg,
        )

    background_tasks.add_task(
        _refresh_task(
            key,
            f"connections/properties refresh (replace={replace})",
            refresh,
            workspace.kg.get_graph_uri(),
        )
    )

    return {
        "message": "Connections and properties refresh started",
        "status": "running",
        "replace": replace,
    }


@app.get(
    "/connections/refresh/status",
    tags=["Connection"],
    responses={
        200: {
            "description": "Refresh status",
            "content": {
                "application/json": {"example": {"status": "idle", "running": False}}
            },
        }
    },
)
async def get_refresh_status(
    workspace: RequestWorkspace = Depends(get_request_workspace),
):
    """
    Whether a refresh of the caller in their current workspace is running:
    `POST /connections/refresh`, `/connection/refresh` or `/property/refresh`.

    It is `running` from the refresh's response until the refresh and the
    connection starts and property updates it queued or relies on have
    ended (an MQTT connection: until the broker answered or the attempt
    failed), then `idle`. Poll it after a refresh until it is idle, then
    read the nodes again: whether a connection started is its `isConnected`.
    Refreshes of other users or in other workspaces are not reported.
    """
    with _refresh_lock:
        running = _refresh_key(workspace) in _refreshes_running

    return {"status": "running" if running else "idle", "running": running}


@app.post(
    "/connection/refresh",
    tags=["Connection"],
    responses={
        200: {
            "description": "Connection refreshed successfully",
            "content": {
                "application/json": {
                    "example": {
                        "message": "Connection refresh started",
                        "connection_uri": "http://example.com/connection/123",
                    }
                }
            },
        },
        400: {
            "description": "Missing connection_uri parameter",
            "content": {
                "application/json": {
                    "example": {"detail": "connection_uri parameter is required"}
                }
            },
        },
        404: {
            "description": "No connection with this URI in the current workspace",
            "content": {
                "application/json": {"example": {"detail": "Connection not found"}}
            },
        },
        409: {
            "description": (
                "A refresh of the caller in the current workspace is running"
            ),
            "content": {
                "application/json": {
                    "example": {"detail": "Another refresh operation is running."}
                }
            },
        },
    },
)
def refresh_connection_by_uri(
    connection_uri: str,
    replace: bool = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
    background_tasks: BackgroundTasks = BackgroundTasks(),
):
    """
    Refresh a specific connection by its URI, in the background.

    Answers 404 if the caller's current workspace has no connection with this
    URI, and 409 while another refresh of the caller in this workspace runs.
    Poll `GET /connections/refresh/status` until it is idle, then read the
    connection again (`isConnected`).

    Parameters:
    - connection_uri: The URI of the connection to refresh (query parameter)
        - replace: If True, stop and restart the connection.
            If False, only start if not running.
    """
    if not connection_uri:
        raise HTTPException(
            status_code=400, detail="connection_uri parameter is required"
        )
    _require_node(workspace, connection_uri, Connection, "Connection not found")

    key = _begin_refresh(
        workspace,
        "Another refresh operation is running. Please wait for it to complete.",
    )

    def refresh():
        refresh_connection(
            connection_uri,
            replace=replace,
            async_start=True,
            username=workspace.user.username,
            kg_connector=workspace.kg,
        )

    background_tasks.add_task(
        _refresh_task(
            key,
            f"refresh of connection {node_ref(connection_uri)} (replace={replace})",
            refresh,
            workspace.kg.get_graph_uri(),
        )
    )

    return {
        "message": "Connection refresh started",
        "connection_uri": connection_uri,
        "replace": replace,
    }


@app.post(
    "/property/refresh",
    tags=["Connection"],
    responses={
        200: {
            "description": "Property refreshed successfully",
            "content": {
                "application/json": {
                    "example": {
                        "message": "Property refresh started",
                        "property_uri": "http://example.com/property/456",
                    }
                }
            },
        },
        400: {
            "description": "Missing property_uri parameter",
            "content": {
                "application/json": {
                    "example": {"detail": "property_uri parameter is required"}
                }
            },
        },
        404: {
            "description": "No property with this URI in the current workspace",
            "content": {
                "application/json": {"example": {"detail": "Property not found"}}
            },
        },
        409: {
            "description": (
                "A refresh of the caller in the current workspace is running"
            ),
            "content": {
                "application/json": {
                    "example": {"detail": "Another refresh operation is running."}
                }
            },
        },
    },
)
def refresh_property_by_uri(
    property_uri: str,
    replace: bool = False,
    workspace: RequestWorkspace = Depends(get_request_workspace),
    background_tasks: BackgroundTasks = BackgroundTasks(),
):
    """
    Refresh a specific property by its URI, in the background.

    Answers 404 if the caller's current workspace has no property with this
    URI, and 409 while another refresh of the caller in this workspace runs.
    Poll `GET /connections/refresh/status` until it is idle.

    Parameters:
    - property_uri: The URI of the property to refresh (query parameter)
        - replace: If True, recreate the property.
            If False, only create if it doesn't exist.
    """
    if not property_uri:
        raise HTTPException(
            status_code=400, detail="property_uri parameter is required"
        )
    _require_node(workspace, property_uri, AbstractAssetProperty, "Property not found")

    key = _begin_refresh(
        workspace,
        "Another refresh operation is running. Please wait for it to complete.",
    )

    def refresh():
        refresh_property(
            property_uri,
            replace=replace,
            async_start=True,
            username=workspace.user.username,
            kg_connector=workspace.kg,
        )

    background_tasks.add_task(
        _refresh_task(
            key,
            f"refresh of property {node_ref(property_uri)} (replace={replace})",
            refresh,
            workspace.kg.get_graph_uri(),
        )
    )

    return {
        "message": "Property refresh started",
        "property_uri": property_uri,
        "replace": replace,
    }
