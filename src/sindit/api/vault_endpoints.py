import requests
from fastapi import Body, HTTPException, Depends, Query
from pydantic import BaseModel
from sindit.common.vault.vault import InvalidSecretPath, VaultFileError
from sindit.initialize_vault import vault_service
from sindit.util.log import logger
from sindit.api.authentication_endpoints import User, get_current_active_user

from sindit.api.api import app
from sindit.api.errors import api_error

STORAGE_ERROR = {
    "description": "The vault's storage could not be read or written",
    "content": {"application/json": {"example": {"detail": "Vault storage error"}}},
}


def _storage_error(action: str, error: Exception) -> HTTPException:
    """A fault of the server's vault storage (a file that cannot be read,
    parsed or written): 500 without detail, since the message names server
    files; the log has the error type."""
    logger.error("Vault storage error while %s (%s)", action, type(error).__name__)
    return HTTPException(status_code=500, detail="Vault storage error")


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
        500: STORAGE_ERROR,
    },
)
def store_secret(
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
    except requests.RequestException as e:
        # HashiCorp Vault not reachable (an OSError too): 503 (BE-32).
        raise api_error(e, "storing a secret")
    except (VaultFileError, OSError) as e:
        raise _storage_error("storing a secret", e)
    except InvalidSecretPath as e:
        # Its message describes the path's form, not the path (B1.6b).
        logger.error("Error storing a secret (%s)", type(e).__name__)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        # Neither the path (the caller's text) nor the value is logged.
        # Only the error type: backend errors can quote the path (BE-32).
        raise api_error(e, "storing a secret")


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
        500: STORAGE_ERROR,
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
    except requests.RequestException as e:
        raise api_error(e, "listing secret paths")
    except (VaultFileError, OSError) as e:
        raise _storage_error("listing secret paths", e)
    except InvalidSecretPath as e:
        # The owner name is checked on reads too; the message describes its
        # form, not the name.
        logger.error("Error listing secret paths (%s)", type(e).__name__)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise api_error(e, "listing secret paths")
