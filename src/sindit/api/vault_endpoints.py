import requests
from fastapi import Body, HTTPException, Depends
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sindit.common.vault.vault import (
    InvalidSecretPath,
    SecretExists,
    SecretNotFound,
    VaultFileError,
    check_secret_path,
)
from sindit.initialize_vault import token_renewer, vault_service
from sindit.util.log import logger
from sindit.api.authentication_endpoints import User, get_current_active_user

from sindit.api.api import app
from sindit.api.errors import SERVICE_UNAVAILABLE, api_error


def _start_token_renewal() -> None:
    """Renew the HashiCorp Vault token in the background (B9.8a)."""
    if token_renewer is not None:
        token_renewer.start()


async def _stop_token_renewal() -> None:
    """Stop the renewal, in a worker thread: the thread may be in a request
    to Vault, which the stop waits for (a few seconds at most)."""
    if token_renewer is not None:
        await run_in_threadpool(token_renewer.stop)


# Starlette 1.x has no app-level event handlers; FastAPI keeps them on its router.
app.router.add_event_handler("startup", _start_token_renewal)
app.router.add_event_handler("shutdown", _stop_token_renewal)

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


SECRET_EXISTS = "A secret is already stored at this path"


class StoreSecretRequest(BaseModel):
    secret_path: str
    secret_value: str
    create_only: bool = Field(
        default=False,
        description="Store only if no secret is stored at the path: an "
        "existing one answers 409 and is kept (B8.1). Default: replace it.",
    )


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
        409: {
            "description": "With create_only: a secret is already stored at "
            "this path; it is kept",
            "content": {"application/json": {"example": {"detail": SECRET_EXISTS}}},
        },
        500: STORAGE_ERROR,
        503: {
            "description": "HashiCorp Vault cannot be reached",
            "content": {
                "application/json": {"example": {"detail": SERVICE_UNAVAILABLE}}
            },
        },
    },
)
def store_secret(
    payload: StoreSecretRequest = Body(...),
    current_user: User = Depends(get_current_active_user),
) -> dict:
    """
    Store a secret in the vault.

    Send ``{"secret_path": ..., "secret_value": ...}`` as the JSON body. The
    query-parameter form is removed (BE-71): URLs end up in access logs and
    proxies, which exposed the secret. Query parameters are ignored; without
    the body the answer is 422.

    With ``"create_only": true`` a path that already holds a secret answers
    409 and the secret is kept; the check and the write are one step (B8.1).
    Without it, a stored secret is replaced.
    """
    secret_path, secret_value = payload.secret_path, payload.secret_value
    try:
        result = vault_service.get_vault(current_user.username).storeSecret(
            secret_path, secret_value, create_only=payload.create_only
        )
        return {"result": result}
    except SecretExists:
        # A fixed text, not logged: neither the path nor the account (B4.2).
        raise HTTPException(status_code=409, detail=SECRET_EXISTS)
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


class DeleteSecretRequest(BaseModel):
    secret_path: str


@app.delete(
    "/vault/secret",
    tags=["Vault"],
    responses={
        200: {
            "description": "The secret was deleted",
            "content": {"application/json": {"example": {"result": True}}},
        },
        400: {
            "description": "The path breaks the secret path rules",
            "content": {
                "application/json": {
                    "example": {"detail": "A secret path has an empty segment"}
                }
            },
        },
        404: {
            "description": "No secret is stored at this path in the caller's vault",
            "content": {
                "application/json": {"example": {"detail": "Secret not found"}}
            },
        },
        500: STORAGE_ERROR,
        503: {
            "description": "HashiCorp Vault cannot be reached",
            "content": {
                "application/json": {"example": {"detail": SERVICE_UNAVAILABLE}}
            },
        },
    },
)
def delete_secret(
    payload: DeleteSecretRequest = Body(...),
    current_user: User = Depends(get_current_active_user),
) -> dict:
    """
    Delete a secret from the caller's own vault (B6.13).

    Send ``{"secret_path": ...}`` as the JSON body, as for ``POST
    /vault/secret``; query parameters are ignored, and without the body the
    answer is 422 (decision 40). A path not stored in the caller's vault
    answers 404 (decision 41). The secret is deleted even if nodes still name
    it: their connectors keep running and are not started again until it is
    stored again (decision 42).
    """
    try:
        # 400 before the vault is opened; the file vault itself deletes
        # older keys literally, which this route does not reach.
        secret_path = check_secret_path(payload.secret_path)
        result = vault_service.get_vault(current_user.username).deleteSecret(
            secret_path
        )
        return {"result": result}
    except SecretNotFound:
        raise HTTPException(status_code=404, detail="Secret not found")
    except requests.RequestException as e:
        raise api_error(e, "deleting a secret")
    except (VaultFileError, OSError) as e:
        raise _storage_error("deleting a secret", e)
    except InvalidSecretPath as e:
        logger.error("Error deleting a secret (%s)", type(e).__name__)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        # Neither the path nor the username is logged (B4.2, B6.2).
        raise api_error(e, "deleting a secret")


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
