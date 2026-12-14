"""HTTP client for the Eclipse Dataspace Connector (EDC) v0.17 Management API.

This client is intentionally small: it only covers the endpoints SINDIT needs
to publish HTTP assets (consumer-pull) with a single open public policy and a
contract definition per asset. Backend (SINDIT) credentials are stored in the
EDC vault and referenced from the asset's data address.

All HTTP traffic is routed through :class:`sindit.util.client_api.ClientAPI`
so that retry / logging behaviour stays consistent with the rest of SINDIT.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

import requests

from sindit.util.client_api import ClientAPI
from sindit.util.log import LogSafe, log_error, logger, redact_url
from sindit.util.outbound import check_url, checked_requests


def _status(response: requests.Response) -> str:
    """The numeric status of an EDC response, nothing the server wrote: error
    bodies (and, through proxies, reason phrases) can echo asset data
    addresses, which hold the callback key."""
    return f"HTTP {response.status_code}"


class EDCManagementClientError(LogSafe, Exception):
    """Raised on any unrecoverable interaction with the EDC Management API.
    Its texts name the request, ids and the numeric status, never what the
    EDC or ``requests`` wrote, nor the endpoint's user info or query, so
    they are logged (B4.2)."""


class EDCAssetOwnedElsewhere(EDCManagementClientError):
    """An asset with the id to publish exists and belongs to another owner, so
    it is not overwritten (BE-15)."""


class EDCManagementClient:
    """Thin sync wrapper around the EDC v0.17 Management API.

    Parameters:
        endpoint: Base URL of the EDC Management API (e.g.
            ``http://provider:19193/management``). The client appends versioned
            paths (``/v3/assets``, ``/v3/policydefinitions`` ...) to this base.
        auth_type: How the management API itself is authenticated. Currently
            only ``"tokenbased"`` is implemented (sets the ``X-Api-Key``
            header). Anything else falls back to no auth header.
        auth_key: The actual API key value for the EDC management endpoint
            (already resolved from the SINDIT vault by the caller).
        timeout: HTTP timeout in seconds for non-GET requests; GET uses
            :class:`ClientAPI`'s built-in long timeout.
    """

    EDC_NS = "https://w3id.org/edc/v0.0.1/ns/"
    DEFAULT_CONTEXT = {"@vocab": EDC_NS, "edc": EDC_NS}

    def __init__(
        self,
        endpoint: str,
        auth_type: str | None = "tokenbased",
        auth_key: str | None = None,
        timeout: float = 10.0,
    ) -> None:
        if not endpoint:
            raise ValueError("EDC management endpoint must be provided")
        self.endpoint = endpoint.rstrip("/")
        # Only an allowed destination, checked again at every connection and
        # redirect (BE-69).
        check_url(self.endpoint)
        self.auth_type = (auth_type or "").lower() or None
        self.__auth_key = auth_key
        self.timeout = timeout
        self._client = ClientAPI(self.endpoint, http=checked_requests)

    # ------------------------------------------------------------------ utils

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.auth_type == "tokenbased" and self.__auth_key:
            headers["X-Api-Key"] = self.__auth_key
        return headers

    def _request(
        self,
        method: str,
        path: str,
        json_body: Any | None = None,
        params: dict[str, Any] | None = None,
        ok_statuses: tuple[int, ...] = (200, 201, 204),
    ) -> requests.Response:
        method = method.upper()
        if not path.startswith("/"):
            path = "/" + path
        headers = self._headers()
        try:
            if method == "GET":
                response = self._client.get_raw(
                    path, retries=0, headers=headers, params=params
                )
            elif method == "POST":
                response = self._client.post(
                    path,
                    json=json_body,
                    retries=0,
                    headers=headers,
                    params=params,
                    timeout=self.timeout,
                )
            elif method == "PUT":
                response = self._client.put(
                    path,
                    json=json_body,
                    retries=0,
                    headers=headers,
                    params=params,
                    timeout=self.timeout,
                )
            elif method == "DELETE":
                response = self._client.delete(
                    path,
                    retries=0,
                    headers=headers,
                    params=params,
                    timeout=self.timeout,
                )
            else:
                raise ValueError(f"Unsupported HTTP method: {method}")
        except requests.RequestException as e:
            raise EDCManagementClientError(
                f"EDC request {method} {redact_url(self.endpoint)}{path} failed "
                f"({type(e).__name__})"
            ) from e

        if response is None:
            # ClientAPI raises the request error after its retries; a None
            # (from a stand-in client) is a hard failure too.
            raise EDCManagementClientError(
                f"EDC request {method} {redact_url(self.endpoint)}{path} "
                "returned no response"
            )

        if response.status_code not in ok_statuses:
            # Status only: EDC bodies can echo data addresses with the
            # callback key (BE-27).
            logger.debug(
                "EDC %s %s%s -> %s",
                method,
                redact_url(self.endpoint),
                path,
                _status(response),
            )
        return response

    # ----------------------------------------------------------------- health

    def health_check(self) -> bool:
        """Return True if the management API answers a simple asset query."""
        try:
            response = self._request(
                "POST",
                "/v3/assets/request",
                json_body={
                    "@context": dict(self.DEFAULT_CONTEXT),
                    "@type": "QuerySpec",
                    "limit": 1,
                },
                ok_statuses=(200,),
            )
            return response.status_code == 200
        except EDCManagementClientError as e:
            log_error("EDC health check failed", e, level=logging.WARNING)
            return False

    # ----------------------------------------------------------------- assets

    # Assets read per request; the EDC answers at most its default (50) to a
    # query without a limit, so the listing pages (BE-64).
    LIST_PAGE_SIZE = 50

    def list_assets(self, query: dict[str, Any] | None = None) -> list[dict]:
        """Every asset matching ``query`` (a QuerySpec's other fields), read
        page by page (``offset``/``limit``) until a short page (BE-64). An
        asset on two pages (the inventory changed meanwhile) is listed once;
        a full page with no new asset (an EDC that ignores ``offset``)
        raises :class:`EDCManagementClientError` rather than loop."""
        assets: dict[str, dict] = {}
        offset = 0
        while True:
            page = self._list_assets_page(query, offset, self.LIST_PAGE_SIZE)
            new = 0
            for asset in page:
                key = asset.get("@id") if isinstance(asset, dict) else None
                if not isinstance(key, str):
                    key = json.dumps(asset, sort_keys=True, default=str)
                if key not in assets:
                    assets[key] = asset
                    new += 1
            if len(page) < self.LIST_PAGE_SIZE:
                return list(assets.values())
            if new == 0:
                raise EDCManagementClientError(
                    f"Failed to list assets: page at offset {offset} repeats "
                    "earlier assets"
                )
            offset += len(page)

    def _list_assets_page(
        self, query: dict[str, Any] | None, offset: int, limit: int
    ) -> list:
        body = {
            "@context": dict(self.DEFAULT_CONTEXT),
            "@type": "QuerySpec",
        }
        if query:
            body.update(query)
        body.update(offset=offset, limit=limit)
        response = self._request(
            "POST", "/v3/assets/request", json_body=body, ok_statuses=(200,)
        )
        if response.status_code != 200:
            raise EDCManagementClientError(
                f"Failed to list assets: {_status(response)}"
            )
        data = response.json()
        if isinstance(data, list):
            return data
        return data.get("@graph", []) or []

    def get_asset(self, asset_id: str) -> dict | None:
        response = self._request(
            "GET", f"/v3/assets/{asset_id}", ok_statuses=(200, 404)
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise EDCManagementClientError(
                f"Failed to get asset {asset_id}: " f"{_status(response)}"
            )
        return response.json()

    def create_asset(
        self,
        asset_payload: dict,
        may_replace: Callable[[dict], bool] | None = None,
    ) -> str:
        """Create an asset, falling back to update if it already exists.

        With ``may_replace``, an existing asset is read first and updated only
        if ``may_replace(existing)`` is true; otherwise
        :class:`EDCAssetOwnedElsewhere` is raised and the asset is unchanged.
        If it is gone by then, nothing is sent and the error is raised too
        (a later publish creates it).

        Returns the asset @id.
        """
        response = self._request(
            "POST", "/v3/assets", json_body=asset_payload, ok_statuses=(200, 201, 409)
        )
        if response.status_code in (200, 201):
            data = response.json()
            return data.get("@id") or asset_payload.get("@id")
        if response.status_code == 409:
            asset_id = asset_payload.get("@id")
            if not asset_id:
                raise EDCManagementClientError(
                    "Asset already exists but no @id provided for update"
                )
            if may_replace is not None:
                existing = self.get_asset(asset_id)
                if existing is None:
                    raise EDCManagementClientError(
                        f"EDC asset {asset_id} conflicted but is gone; not updated"
                    )
                if not may_replace(existing):
                    raise EDCAssetOwnedElsewhere(
                        f"EDC asset {asset_id} belongs to another dataspace or "
                        "workspace; not updated"
                    )
            self.update_asset(asset_id, asset_payload)
            return asset_id
        raise EDCManagementClientError(f"Failed to create asset: {_status(response)}")

    def update_asset(self, asset_id: str, asset_payload: dict) -> None:
        response = self._request(
            "PUT", "/v3/assets", json_body=asset_payload, ok_statuses=(200, 204)
        )
        if response.status_code not in (200, 204):
            raise EDCManagementClientError(
                f"Failed to update asset {asset_id}: " f"{_status(response)}"
            )

    def delete_asset_unless_agreed(self, asset_id: str) -> str:
        """Delete an asset unless a contract agreement references it; never
        deletes agreements. Returns ``"deleted"``, ``"absent"`` or
        ``"referenced"`` (kept); raises on any other answer."""
        response = self._request(
            "DELETE", f"/v3/assets/{asset_id}", ok_statuses=(200, 204, 404, 409)
        )
        outcome = {200: "deleted", 204: "deleted", 404: "absent", 409: "referenced"}
        if response.status_code not in outcome:
            raise EDCManagementClientError(
                f"Failed to delete asset {asset_id}: {_status(response)}"
            )
        return outcome[response.status_code]

    def delete_asset(self, asset_id: str) -> bool:
        response = self._request(
            "DELETE", f"/v3/assets/{asset_id}", ok_statuses=(200, 204, 404, 409)
        )
        if response.status_code == 409:
            # Asset is locked by one or more contract agreements. Delete them
            # first, then retry.
            agreements = self.list_agreements_for_asset(asset_id)
            if not agreements:
                logger.warning(
                    "EDC asset %s blocked by agreement(s) but none found via query; "
                    "asset will remain.",
                    asset_id,
                )
                return False
            for agreement in agreements:
                agreement_id = agreement.get("@id")
                if agreement_id:
                    self.delete_agreement(agreement_id)
            # Retry deletion now that agreements are gone.
            retry = self._request(
                "DELETE", f"/v3/assets/{asset_id}", ok_statuses=(200, 204, 404, 409)
            )
            if retry.status_code not in (200, 204):
                logger.warning(
                    "EDC asset %s still could not be deleted after removing %d "
                    "agreement(s): %s",
                    asset_id,
                    len(agreements),
                    _status(retry),
                )
                return False
            return True
        return response.status_code in (200, 204)

    # -------------------------------------------------------- contract agreements

    def list_agreements_for_asset(self, asset_id: str) -> list[dict]:
        """Return all contract agreements whose ``assetId`` matches ``asset_id``."""
        body = {
            "@context": dict(self.DEFAULT_CONTEXT),
            "@type": "QuerySpec",
            "filterExpression": [
                {
                    "@type": "Criterion",
                    "operandLeft": "assetId",
                    "operator": "=",
                    "operandRight": asset_id,
                }
            ],
        }
        try:
            response = self._request(
                "POST",
                "/v3/contractagreements/request",
                json_body=body,
                ok_statuses=(200,),
            )
            if response.status_code != 200:
                return []
            data = response.json()
            return data if isinstance(data, list) else data.get("@graph", []) or []
        except EDCManagementClientError as e:
            log_error(
                "Failed to list agreements for asset %s",
                e,
                asset_id,
                level=logging.WARNING,
            )
            return []

    def delete_agreement(self, agreement_id: str) -> bool:
        """Delete a contract agreement by id. Returns True on success."""
        try:
            response = self._request(
                "DELETE",
                f"/v3/contractagreements/{agreement_id}",
                ok_statuses=(200, 204, 404),
            )
            return response.status_code in (200, 204)
        except EDCManagementClientError as e:
            log_error(
                "Failed to delete agreement %s", e, agreement_id, level=logging.WARNING
            )
            return False

    # --------------------------------------------------------------- policies

    def create_policy_definition(self, payload: dict) -> str:
        response = self._request(
            "POST",
            "/v3/policydefinitions",
            json_body=payload,
            ok_statuses=(200, 201, 409),
        )
        if response.status_code in (200, 201):
            data = response.json()
            return data.get("@id") or payload.get("@id")
        if response.status_code == 409:
            return payload.get("@id")
        raise EDCManagementClientError(
            f"Failed to create policy definition: " f"{_status(response)}"
        )

    def get_policy_definition(self, policy_id: str) -> dict | None:
        response = self._request(
            "GET",
            f"/v3/policydefinitions/{policy_id}",
            ok_statuses=(200, 404),
        )
        if response.status_code == 404:
            return None
        return response.json()

    # ----------------------------------------------------- contract definition

    def create_contract_definition(self, payload: dict) -> str:
        response = self._request(
            "POST",
            "/v3/contractdefinitions",
            json_body=payload,
            ok_statuses=(200, 201, 409),
        )
        if response.status_code in (200, 201):
            data = response.json()
            return data.get("@id") or payload.get("@id")
        if response.status_code == 409:
            return payload.get("@id")
        raise EDCManagementClientError(
            f"Failed to create contract definition: " f"{_status(response)}"
        )

    def delete_contract_definition(
        self, contract_def_id: str, strict: bool = False
    ) -> bool:
        """True if deleted, False if absent or (unless ``strict``, which
        raises then) the EDC answered anything else."""
        response = self._request(
            "DELETE",
            f"/v3/contractdefinitions/{contract_def_id}",
            ok_statuses=(200, 204, 404),
        )
        if strict and response.status_code not in (200, 204, 404):
            raise EDCManagementClientError(
                f"Failed to delete contract definition {contract_def_id}: "
                f"{_status(response)}"
            )
        return response.status_code in (200, 204)

    # ----------------------------------------------------------------- secret

    def put_secret(self, name: str, value: str) -> None:
        """Upsert a secret in the EDC vault via the Management API.

        EDC 0.17 exposes ``POST /v3/secrets`` to create and ``PUT /v3/secrets``
        to update. We treat 409 on create as an update.
        """
        payload = {
            "@context": dict(self.DEFAULT_CONTEXT),
            "@id": name,
            "value": value,
        }
        response = self._request(
            "POST", "/v3/secrets", json_body=payload, ok_statuses=(200, 201, 409)
        )
        if response.status_code in (200, 201):
            return
        if response.status_code == 409:
            response = self._request(
                "PUT", "/v3/secrets", json_body=payload, ok_statuses=(200, 204)
            )
            if response.status_code in (200, 204):
                return
        raise EDCManagementClientError(
            f"Failed to put secret {name}: " f"{_status(response)}"
        )

    def delete_secret(self, name: str) -> bool:
        response = self._request(
            "DELETE", f"/v3/secrets/{name}", ok_statuses=(200, 204, 404)
        )
        return response.status_code in (200, 204)
