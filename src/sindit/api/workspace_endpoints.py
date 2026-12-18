import asyncio

from fastapi import Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from sindit.ai_inference.setup_ai_inference import stop_workspace_invokers
from sindit.authentication.models import Workspace
from sindit.authentication.workspace_service import (
    DefaultWorkspaceKept,
    UsernameCollisionError,
    WorkspaceExists,
    WorkspaceGraphShared,
    WorkspaceNotFound,
)
from sindit.connectors.property_s3 import _upload_poller
from sindit.connectors.setup_connectors import (
    startup_loading,
    stop_workspace_connectors,
)
from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.api.authentication_endpoints import (
    RequestWorkspace,
    User,
    get_current_active_user,
    get_request_account,
    get_request_workspace,
)
from sindit.dataspace.setup_dataspace import (
    forget_workspace_dataspaces,
    load_dataspaces_for_current_graph,
    reconcile_dataspace,
    take_down_workspace_dataspaces,
)


from sindit.api.api import app
from sindit.api.connection_endpoints import (
    end_reserved_refreshes,
    reserve_refreshes,
)
from sindit.api.errors import api_error
from sindit.api.workspace_writes import one_write_per_workspace
from sindit.initialize_authentication import workspaceService
from sindit.util.log import account_ref, logger
from sindit.util.runtime_registry import (
    close_workspace,
    reopen_workspace,
    workspace_gone,
)

WORKSPACE_EXISTS = "A workspace with this name already exists"
# Fixed answers of DELETE /ws/workspace: they name neither the workspace nor
# the account (B4.2). One text whether the workspace is unknown or another
# account's, as for X-Workspace.
WORKSPACE_NOT_FOUND = "The body does not name one of this account's workspaces"
DEFAULT_WORKSPACE_KEPT = "DefaultWorkspace cannot be deleted"
WORKSPACE_GRAPH_SHARED = (
    "This workspace's graph is not used by this workspace alone, so it is "
    "not deleted"
)
REFRESH_RUNNING = (
    "A connection refresh of this workspace is running; delete the workspace "
    "when it has ended"
)


@app.get(
    "/ws/get",
    tags=["Workspace"],
    responses={
        200: {
            "description": "Successful response",
            "content": {
                "application/json": {
                    "example": {
                        "workspace_uri": "new-graph-uri",
                    }
                }
            },
        },
        400: {
            "description": "Bad request",
            "content": {
                "application/json": {
                    "example": {"detail": "Failed to get workspace: error message"}
                }
            },
        },
    },
)
def get_workspace(
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> Workspace:
    """
    Get the name (uri) of the workspace of this request: the one the
    X-Workspace header names, or without it the current workspace.
    """
    return workspace.record


@app.get(
    "/ws/list",
    tags=["Workspace"],
    responses={
        200: {
            "description": "Successful response",
            "content": {
                "application/json": {
                    "example": [
                        "workspace1",
                        "workspace2",
                        "workspace3",
                    ]
                }
            },
        },
        400: {
            "description": "Bad request",
            "content": {
                "application/json": {
                    "example": {"detail": "Failed to get workspaces: error message"}
                }
            },
        },
    },
)
def get_workspaces(
    current_user: User = Depends(get_current_active_user),
) -> list[Workspace]:
    """
    Get a list of all available workspaces.
    """
    try:
        return workspaceService.list_workspaces(current_user)
    except Exception as e:
        raise api_error(e, "getting workspaces")


@app.post(
    "/ws/switch",
    tags=["Workspace"],
    responses={
        200: {
            "description": "Successful response",
            "content": {
                "application/json": {
                    "example": {
                        "workspace_uri": "new-graph-uri",
                    }
                }
            },
        },
        400: {
            "description": "Bad request",
            "content": {
                "application/json": {
                    "example": {"detail": "Failed to switch workspace: error message"}
                }
            },
        },
        409: {
            "description": "With create_only: the account already has a "
            "workspace of this name; nothing is created and the current "
            "workspace stays",
            "content": {"application/json": {"example": {"detail": WORKSPACE_EXISTS}}},
        },
    },
)
def switch_workspace(
    workspace_name: str,
    create_only: bool = Query(
        default=False,
        description="Only create: a name the account already uses answers 409, "
        "and nothing is created or switched (B8.2). Default: switch to it.",
    ),
    current_user: User = Depends(get_request_account),
):
    """
    Switch to a workspace, creating it if the account has none of that name:
    it becomes the current workspace, which requests without an X-Workspace
    header use (requests with one use the workspace it names).

    With ``create_only=true`` a name the account already uses answers 409 and
    neither creates nor switches; the check and the creation are one step
    (B8.2).
    """
    try:
        # Created (or found) and bound in one step: the connector belongs to
        # this workspace, not to one created after its delete (B10.1).
        with workspaceService.selecting():
            if not create_only:
                # As before B8.2, when the login dependency read the current
                # workspace: an account without workspaces gets
                # DefaultWorkspace too. A create-only request creates only
                # the one it names.
                workspaceService.get_current_workspace(current_user)
            new_workspace = workspaceService.create_workspace(
                current_user, workspace_name, create_only=create_only
            )
            kg = sindit_kg_connector.for_graph(new_workspace.uri.strip())
        # The dataspaces of the workspace switched to, read through a
        # connector bound to it (BE-01). Later
        # requests read the new workspace from the registry.
        load_dataspaces_for_current_graph(
            force=True, username=current_user.username, kg_connector=kg
        )
        return new_workspace
        # TODO: switching to a new workspace should also
        # stop/clean up all connections and properties

    except WorkspaceExists:
        # A fixed text, not logged: neither the name nor the account (B4.2).
        raise HTTPException(status_code=409, detail=WORKSPACE_EXISTS)
    except UsernameCollisionError as e:
        # Another account took the graph name after the login dependency
        # checked it (concurrent first requests): refused as there (BE-13).
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        raise api_error(e, "setting workspace")


class DeleteWorkspaceRequest(BaseModel):
    """The body of ``DELETE /ws/workspace``: nothing of it goes in the URL."""

    workspace: str = Field(
        description="The workspace to delete: a workspace name as in POST "
        "/ws/switch, or a workspace URI of the caller (matched as the "
        "X-Workspace header is)."
    )


def _workspace_to_delete(
    payload: DeleteWorkspaceRequest = Body(...),
    current_user: User = Depends(get_request_account),
) -> RequestWorkspace:
    """Dependency: the caller's workspace the body names, bound as a
    request's workspace is (its write lock, its graph); 404 if it names none
    of the caller's workspaces (also another account's)."""
    try:
        # Looked up and bound in one step (see get_request_workspace).
        with workspaceService.selecting():
            workspace = workspaceService.find_workspace(current_user, payload.workspace)
            kg = (
                None
                if workspace is None
                else sindit_kg_connector.for_graph(workspace.uri.strip())
            )
    except UsernameCollisionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    if workspace is None:
        raise HTTPException(status_code=404, detail=WORKSPACE_NOT_FOUND)
    return RequestWorkspace(
        user=current_user, uri=kg.get_graph_uri(), kg=kg, record=workspace
    )


async def _after_startup_loading(
    workspace: RequestWorkspace = Depends(_workspace_to_delete),
) -> RequestWorkspace:
    """Dependency: the workspace to delete, once the startup loading of its
    connections has returned (B7.1), awaited on the event loop."""
    loading = startup_loading(workspace.uri)
    if loading is not None and not loading.done():
        # Shielded: a request that stops waiting leaves it to the loader.
        await asyncio.shield(asyncio.wrap_future(loading))
    return workspace


@app.delete(
    "/ws/workspace",
    tags=["Workspace"],
    responses={
        200: {"description": "Deleted; the body is the account's current workspace"},
        403: {
            "description": "The account is refused, or an X-Workspace header "
            "names none of its workspaces"
        },
        404: {
            "description": "The body names none of the caller's workspaces "
            "(also one of another account); nothing changed",
            "content": {
                "application/json": {"example": {"detail": WORKSPACE_NOT_FOUND}}
            },
        },
        409: {
            "description": "DefaultWorkspace (never deleted), a workspace whose "
            "graph another workspace also uses, or a connection refresh of the "
            "workspace is running; nothing changed",
            "content": {
                "application/json": {"example": {"detail": DEFAULT_WORKSPACE_KEPT}}
            },
        },
        503: {
            "description": "The knowledge graph could not be reached; delete "
            "again to finish"
        },
    },
)
@one_write_per_workspace(refuse_deleted=False)
def delete_workspace(
    workspace: RequestWorkspace = Depends(_after_startup_loading),
) -> Workspace:
    """
    Delete one of the caller's workspaces: its connections, properties, AI
    invokers and dataspaces stop, its dataspaces' EDC offers are withdrawn
    (contract agreements are kept), and its knowledge graph is removed. The
    caller's vault secrets are kept.

    Send ``{"workspace": ...}`` as the JSON body: a workspace name as in
    ``POST /ws/switch``, or a workspace URI. ``DefaultWorkspace`` is never
    deleted (409). Deleting the current workspace makes ``DefaultWorkspace``
    current (created if the account has none). Answers the account's current
    workspace afterwards. Requests that name the deleted workspace in
    ``X-Workspace`` then answer 403.

    Runs after the other writes of that workspace and after its startup
    loading; answers 409 while a connection refresh of it runs. If a step
    fails, the workspace stays listed with its runtimes stopped: delete it
    again to finish (B10.1, decisions 49 and 50).
    """
    user = workspace.user
    if workspace_gone(workspace.kg):
        # Deleted by another request meanwhile (and maybe created again: then
        # the body named the deleted one).
        raise HTTPException(status_code=404, detail=WORKSPACE_NOT_FOUND)
    try:
        workspaceService.check_deletable(user, workspace.record)
    except WorkspaceNotFound:
        # Deleted by another request meanwhile.
        raise HTTPException(status_code=404, detail=WORKSPACE_NOT_FOUND)
    except DefaultWorkspaceKept:
        raise HTTPException(status_code=409, detail=DEFAULT_WORKSPACE_KEPT)
    except WorkspaceGraphShared:
        raise HTTPException(status_code=409, detail=WORKSPACE_GRAPH_SHARED)
    except UsernameCollisionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    if not reserve_refreshes(user.username, workspace.uri):
        raise HTTPException(status_code=409, detail=REFRESH_RUNNING)
    try:
        # From here on nothing of the workspace is installed: a start,
        # refresh or startup loading under way stops what it starts.
        close_workspace(workspace.uri)
        dataspaces = []
        try:
            stop_workspace_connectors(workspace.uri)
            stop_workspace_invokers(workspace.uri)
            _upload_poller.unregister_workspace(workspace.uri)
            dataspaces = take_down_workspace_dataspaces(
                user.username, kg_connector=workspace.kg
            )
            workspace.kg.drop_workspace_graph()
            current = workspaceService.delete_workspace(user, workspace.record)
        except Exception as e:
            if workspaceService.is_stored(user, workspace.record):
                # Still listed: its runtimes may run again (a refresh), its
                # dataspaces start again on the next request, and a delete
                # again finishes it.
                reopen_workspace(workspace.uri)
                for node_uri in dataspaces:
                    reconcile_dataspace(workspace.uri, node_uri)
            else:
                # Removed, though maybe not yet on disk: it stays deleted.
                forget_workspace_dataspaces(workspace.uri, dataspaces)
            raise api_error(e, "deleting a workspace")
        forget_workspace_dataspaces(workspace.uri, dataspaces)
    finally:
        end_reserved_refreshes(user.username, workspace.uri)
    logger.info("Deleted a workspace of account %s", account_ref(user.username))
    return current
