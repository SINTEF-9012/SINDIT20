from dataclasses import dataclass

from sindit.api.api import app


from typing import Annotated


from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm


from sindit.authentication.models import User, Token
from sindit.authentication.workspace_service import UsernameCollisionError


from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.initialize_authentication import authService, workspaceService
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")


async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)]) -> User:
    return authService.verify_token(token)


@dataclass(frozen=True)
class RequestWorkspace:
    """The caller of a request and their current workspace.

    ``kg`` reads and writes that workspace's graph only, for the whole request
    and for any worker it is handed to, whatever graph other requests select
    on the shared KG connector (BE-01, decision 1; "B2 design" in
    docs/review-2026-12-fix-plan.md)."""

    user: User
    uri: str
    kg: SINDITKGConnector


async def get_request_workspace(
    current_user: Annotated[User, Depends(get_current_user)],
) -> RequestWorkspace:
    """Dependency: the active caller and their workspace, read once per
    request (FastAPI caches it, so ``get_current_active_user`` in the same
    request sees the same workspace)."""
    if current_user.disabled:
        raise HTTPException(status_code=400, detail="Inactive user")
    try:
        current_workspace = workspaceService.get_current_workspace(current_user)
    except UsernameCollisionError as e:
        # Another account owns the workspace graph name this username maps to
        # (BE-13): the account is refused on every route, before any graph is
        # selected.
        raise HTTPException(status_code=403, detail=str(e))
    kg = sindit_kg_connector.for_graph(current_workspace.uri.strip())
    # Legacy (BE-01): background workers that are not given ``kg`` yet read
    # the shared connector's graph, so every login still selects it, as
    # before. The routes no longer use it. Removed at the end of B2.1b, once
    # every worker carries its workspace (decision 26).
    sindit_kg_connector.set_graph_uri(kg.get_graph_uri())
    return RequestWorkspace(user=current_user, uri=kg.get_graph_uri(), kg=kg)


async def get_current_active_user(
    workspace: Annotated[RequestWorkspace, Depends(get_request_workspace)],
) -> User:
    return workspace.user


@app.post("/token", tags=["Vault"])
async def login_for_access_token(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
) -> Token:
    access_token = authService.create_access_token(
        username=form_data.username, password=form_data.password
    )
    return access_token


@app.get("/users/me/", response_model=User, tags=["Vault"])
async def read_users_me(
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    return current_user
