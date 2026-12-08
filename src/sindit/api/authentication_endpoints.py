from dataclasses import dataclass

from sindit.api.api import app


from typing import Annotated


from fastapi import Depends, Header, HTTPException, Response, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm


from sindit.authentication.models import (
    RefreshTokenRequest,
    Token,
    User,
    Workspace,
)
from sindit.authentication.workspace_service import UsernameCollisionError


from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.initialize_authentication import authService, workspaceService
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")


def get_current_user(token: Annotated[str, Depends(oauth2_scheme)]) -> User:
    return authService.verify_token(token)


@dataclass(frozen=True)
class RequestWorkspace:
    """The caller of a request and their current workspace.

    ``kg`` reads and writes that workspace's graph only, for the whole request
    and for any worker it is handed to, whatever other requests do (BE-01,
    decision 1; "B2 design" in docs/review-2026-12-fix-plan.md)."""

    user: User
    uri: str
    kg: SINDITKGConnector
    record: Workspace


# The answer to an X-Workspace header that names none of the caller's
# workspaces. One status and text whether the name is unknown or another
# account's, so the answer does not tell whether another account has it.
UNKNOWN_WORKSPACE = "X-Workspace does not name one of this account's workspaces"


def get_request_workspace(
    current_user: Annotated[User, Depends(get_current_user)],
    x_workspace: Annotated[
        str | None,
        Header(
            description=(
                "The workspace this request reads and writes: a workspace "
                "name as in POST /ws/switch, or a workspace URI of the "
                "caller. Without it, the current workspace (the last one "
                "switched to). A value naming none of the caller's "
                "workspaces answers 403."
            ),
        ),
    ] = None,
) -> RequestWorkspace:
    """Dependency: the active caller and the workspace of this request, read
    once per request (FastAPI caches it, so ``get_current_active_user`` in the
    same request sees the same workspace).

    The workspace is the one the ``X-Workspace`` header names, if the request
    has one, so each browser tab can work in its own workspace (X-06,
    decision 12); otherwise the caller's current workspace, as before."""
    if current_user.disabled:
        raise HTTPException(status_code=400, detail="Inactive user")
    try:
        if x_workspace is None:
            workspace = workspaceService.get_current_workspace(current_user)
        else:
            workspace = workspaceService.find_workspace(current_user, x_workspace)
    except UsernameCollisionError as e:
        # Another account owns the workspace graph name this username maps to
        # (BE-13): the account is refused on every route, before any graph is
        # selected.
        raise HTTPException(status_code=403, detail=str(e))
    if workspace is None:
        raise HTTPException(status_code=403, detail=UNKNOWN_WORKSPACE)
    # Bound to the request's workspace; the shared root connector has no
    # workspace graph and is never changed by a login (BE-01, decision 26).
    kg = sindit_kg_connector.for_graph(workspace.uri.strip())
    return RequestWorkspace(
        user=current_user, uri=kg.get_graph_uri(), kg=kg, record=workspace
    )


def get_current_active_user(
    workspace: Annotated[RequestWorkspace, Depends(get_request_workspace)],
) -> User:
    return workspace.user


@app.post("/token", tags=["Vault"])
def login_for_access_token(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
) -> Token:
    access_token = authService.create_access_token(
        username=form_data.username, password=form_data.password
    )
    return access_token


@app.post("/token/refresh", tags=["Vault"])
def refresh_access_token(body: RefreshTokenRequest) -> Token:
    """A new access token and refresh token for a refresh token from
    ``/token`` or an earlier refresh, which is then spent (X-03). 401 if the
    refresh token is unknown, expired, spent or revoked, or the account may
    no longer sign in; 503 if the authentication service is not available."""
    return authService.refresh_access_token(body.refresh_token)


@app.post("/token/logout", status_code=status.HTTP_204_NO_CONTENT, tags=["Vault"])
def logout(body: RefreshTokenRequest) -> Response:
    """End the sign-in of a refresh token: its tokens no longer refresh.
    Answers 204 for any refresh token, also one that is no longer valid, and
    needs no access token; 503 if the authentication service is not
    available."""
    authService.logout(body.refresh_token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.get("/users/me/", response_model=User, tags=["Vault"])
async def read_users_me(
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    return current_user
