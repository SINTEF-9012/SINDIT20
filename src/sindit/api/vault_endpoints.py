from fastapi import Body, HTTPException, Depends, Query
from pydantic import BaseModel
from sindit.initialize_vault import vault_service
from sindit.util.log import logger
from sindit.api.authentication_endpoints import User, get_current_active_user

from sindit.api.api import app


class StoreSecretRequest(BaseModel):
    secret_path: str
    secret_value: str


@app.post(
    "/vault/secret",
    tags=["Vault"],
    responses={
        200: {
            "description": "Successful response",
            "content": {"application/json": {"example": {"result": "true"}}},
        },
        400: {
            "description": "Bad request",
            "content": {
                "application/json": {
                    "example": {"detail": "Failed to store secret: error message"}
                }
            },
        },
    },
)
async def store_secret(
    payload: StoreSecretRequest | None = Body(None),
    secret_path: str
    | None = Query(
        None, deprecated=True, description="Deprecated: send in the JSON body"
    ),
    secret_value: str
    | None = Query(
        None, deprecated=True, description="Deprecated: send in the JSON body"
    ),
    current_user: User = Depends(get_current_active_user),
) -> dict:
    """
    Store a secret in the vault.

    Send ``{"secret_path": ..., "secret_value": ...}`` as the JSON body. Passing them
    as query parameters still works for older clients but is deprecated: URLs end up
    in access logs and proxies, which exposes the secret.
    """
    if payload is not None:
        secret_path, secret_value = payload.secret_path, payload.secret_value
    elif secret_path is not None and secret_value is not None:
        # The path is not logged: it is the caller's text.
        logger.warning(
            "A secret was sent as URL query parameters (deprecated); "
            "send it in the JSON body instead"
        )
    else:
        raise HTTPException(
            status_code=422,
            detail="secret_path and secret_value are required in the JSON body",
        )
    try:
        result = vault_service.get_vault(current_user.username).storeSecret(
            secret_path, secret_value
        )
        return {"result": result}
    except Exception as e:
        # Neither the path (the caller's text) nor the value is logged.
        # Only the error type: backend errors can quote the path.
        logger.error("Error storing a secret (%s)", type(e).__name__)
        raise HTTPException(status_code=400, detail=str(e))


@app.get(
    "/vault/path",
    tags=["Vault"],
    responses={
        200: {
            "description": "Successful response",
            "content": {
                "application/json": {"example": {"secret_paths": ["path1", "path2"]}}
            },
        },
        400: {
            "description": "Bad request",
            "content": {
                "application/json": {
                    "example": {"detail": "Failed to get secret: error message"}
                }
            },
        },
    },
)
def list_secret_paths(
    current_user: User = Depends(get_current_active_user),
) -> dict:
    """
    List all secret paths in the vault.
    """
    # Not async: listing HashiCorp Vault makes one blocking request per
    # folder, so FastAPI runs this in its thread pool.
    try:
        return {
            "secret_paths": vault_service.get_vault(
                current_user.username
            ).listSecretPaths()
        }
    except Exception as e:
        logger.error(f"Error listing secret paths: {e}")
        raise HTTPException(status_code=400, detail=str(e))
