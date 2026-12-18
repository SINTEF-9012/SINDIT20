import json
from dataclasses import dataclass

from sindit.api.api import app


from typing import Annotated


from fastapi import Depends, Header, HTTPException, Request, Response, status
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
    decision 1)."""

    user: User
    uri: str
    kg: SINDITKGConnector
    record: Workspace


# The answer to an X-Workspace header that names none of the caller's
# workspaces. One status and text whether the name is unknown or another
# account's, so the answer does not tell whether another account has it.
UNKNOWN_WORKSPACE = "X-Workspace does not name one of this account's workspaces"

XWorkspace = Annotated[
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
]


def get_request_account(
    current_user: Annotated[User, Depends(get_current_user)],
    x_workspace: XWorkspace = None,
) -> User:
    """Dependency: the active caller, refused as :func:`get_request_workspace`
    refuses (400 inactive, 403 for a refused account or an ``X-Workspace``
    header naming none of the caller's workspaces), but it never creates a
    workspace: without the header, an account without workspaces gets none
    (``POST /ws/switch``, B8.2)."""
    if current_user.disabled:
        raise HTTPException(status_code=400, detail="Inactive user")
    try:
        if x_workspace is None:
            workspaceService.check_account(current_user)
        elif workspaceService.find_workspace(current_user, x_workspace) is None:
            raise HTTPException(status_code=403, detail=UNKNOWN_WORKSPACE)
    except UsernameCollisionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return current_user


def get_request_workspace(
    current_user: Annotated[User, Depends(get_current_user)],
    x_workspace: XWorkspace = None,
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
        # Looked up and bound in one step: the connector belongs to the
        # workspace found, not to one created after its delete (B10.1).
        with workspaceService.selecting():
            if x_workspace is None:
                workspace = workspaceService.get_current_workspace(current_user)
            else:
                workspace = workspaceService.find_workspace(current_user, x_workspace)
            # Bound to the request's workspace; the shared root connector has
            # no workspace graph and is never changed by a login (BE-01,
            # decision 26).
            kg = (
                None
                if workspace is None
                else sindit_kg_connector.for_graph(workspace.uri.strip())
            )
    except UsernameCollisionError as e:
        # Another account owns the workspace graph name this username maps to
        # (BE-13): the account is refused on every route, before any graph is
        # selected.
        raise HTTPException(status_code=403, detail=str(e))
    if workspace is None:
        raise HTTPException(status_code=403, detail=UNKNOWN_WORKSPACE)
    return RequestWorkspace(
        user=current_user, uri=kg.get_graph_uri(), kg=kg, record=workspace
    )


def get_current_active_user(
    workspace: Annotated[RequestWorkspace, Depends(get_request_workspace)],
) -> User:
    return workspace.user


# Token answers carry credentials: no cache may keep them (RFC 6749, 5.1).
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


@app.post("/token", tags=["Vault"])
def login_for_access_token(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    response: Response,
) -> Token:
    access_token = authService.create_access_token(
        username=form_data.username, password=form_data.password
    )
    response.headers.update(NO_STORE)
    return access_token


# The answer to a body that is not {"refresh_token": "<text>"}. Fixed, so a
# refresh token sent under another key is not echoed back, as FastAPI's own
# 422 answer would (it lists the input).
INVALID_REFRESH_BODY = 'The body must be a JSON object {"refresh_token": "..."}'
MAX_REFRESH_TOKEN_LENGTH = 16384


async def refresh_token_of_body(request: Request) -> str:
    """Dependency: the refresh token of the JSON body. 422 with a fixed
    detail for any other body; the token is never in a URL (X-03)."""
    try:
        body = json.loads(await request.body())
    except (ValueError, RecursionError):
        body = None
    token = body.get("refresh_token") if isinstance(body, dict) else None
    if not isinstance(token, str) or len(token) > MAX_REFRESH_TOKEN_LENGTH:
        raise HTTPException(status_code=422, detail=INVALID_REFRESH_BODY)
    try:
        # JSON escapes can give unpaired surrogates, which no token has.
        token.encode("utf-8")
    except UnicodeEncodeError:
        raise HTTPException(status_code=422, detail=INVALID_REFRESH_BODY)
    return token


_REFRESH_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {"schema": RefreshTokenRequest.model_json_schema()}
        },
    }
}


@app.post("/token/refresh", tags=["Vault"], openapi_extra=_REFRESH_BODY)
def refresh_access_token(
    refresh_token: Annotated[str, Depends(refresh_token_of_body)],
    response: Response,
) -> Token:
    """A new access token and refresh token for a refresh token from
    ``/token`` or an earlier refresh, which is then spent (X-03). 401 if the
    refresh token is unknown, expired, spent or revoked, or the account may
    no longer sign in; 503 if the authentication service is not available."""
    token = authService.refresh_access_token(refresh_token)
    response.headers.update(NO_STORE)
    return token


@app.post(
    "/token/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["Vault"],
    openapi_extra=_REFRESH_BODY,
)
def logout(refresh_token: Annotated[str, Depends(refresh_token_of_body)]) -> Response:
    """End the sign-in of a refresh token: its tokens no longer refresh.
    Answers 204 for any refresh token, also one that is no longer valid, and
    needs no access token; 503 if the authentication service is not
    available or the end of the sign-in could not be stored yet."""
    authService.logout(refresh_token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.get("/users/me/", response_model=User, tags=["Vault"])
async def read_users_me(
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    return current_user
