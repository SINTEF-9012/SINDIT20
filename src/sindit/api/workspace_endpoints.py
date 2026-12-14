from fastapi import Depends, HTTPException, Query
from sindit.authentication.models import Workspace
from sindit.authentication.workspace_service import (
    UsernameCollisionError,
    WorkspaceExists,
)
from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.api.authentication_endpoints import (
    RequestWorkspace,
    User,
    get_current_active_user,
    get_request_account,
    get_request_workspace,
)
from sindit.dataspace.setup_dataspace import load_dataspaces_for_current_graph


from sindit.api.api import app
from sindit.api.errors import api_error
from sindit.initialize_authentication import workspaceService

WORKSPACE_EXISTS = "A workspace with this name already exists"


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
        if not create_only:
            # As before B8.2, when the login dependency read the current
            # workspace: an account without workspaces gets DefaultWorkspace
            # too. A create-only request creates only the one it names.
            workspaceService.get_current_workspace(current_user)
        new_workspace = workspaceService.create_workspace(
            current_user, workspace_name, create_only=create_only
        )
        # The dataspaces of the workspace switched to, read through a
        # connector bound to it (BE-01). Later
        # requests read the new workspace from the registry.
        load_dataspaces_for_current_graph(
            force=True,
            username=current_user.username,
            kg_connector=sindit_kg_connector.for_graph(new_workspace.uri.strip()),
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
