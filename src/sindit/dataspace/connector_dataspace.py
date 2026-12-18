"""Dataspace connector that publishes SINDIT KG nodes into an EDC.

This connector reuses the existing :class:`Connector` base class for
bookkeeping (uri, kg_connector, is_connected, observers_lock, ...) but the
"observer" semantics inherited from :class:`Connector` are unused: dataspace
publishing is outbound rather than inbound, so :meth:`notify` is never called.

The connector orchestrates two things:

1. Publishes / unpublishes / reconciles EDC HTTP assets that point back at
   ``GET /dataspace/node`` of the SINDIT API.
2. Authenticates incoming EDC data-plane callbacks via a static
   ``X-Api-Key`` header whose value is stored in the SINDIT vault.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

from sindit.connectors.connector import Connector
from sindit.connectors.connector_factory import ObjectBuilder, connector_factory
from sindit.dataspace.edc_client import (
    EDCAssetOwnedElsewhere,
    EDCManagementClient,
    EDCManagementClientError,
)
from sindit.dataspace.edc_mapping import (
    DEFAULT_PUBLIC_POLICY_ID,
    asset_belongs_to,
    asset_node_uri,
    build_contract_definition,
    build_default_public_policy,
    build_http_asset,
    contract_definition_id_for,
    edc_asset_id,
    id_for_log,
    is_legacy_asset,
    legacy_edc_asset_id,
)
from sindit.common.semantic_knowledge_graph.rdf_model import UnknownNodeClass
from sindit.knowledge_graph.dataspace_model import DataspaceManagement
from sindit.knowledge_graph.graph_model import AbstractAsset, AbstractAssetProperty
from sindit.knowledge_graph.kg_connector import NodeNotFound, SINDITKGConnector
from sindit.util.log import log_error, logger, node_ref

# Why a node is in the ``failed`` of a publish, unpublish or sync: fixed
# texts, never an EDC body or exception text (B3.4c).
NOT_FOUND = "not found"
NOT_PUBLISHABLE = "not publishable"
NOT_PUBLISHED = "not published"
OWNED_ELSEWHERE = "owned by another dataspace or workspace"
AGREEMENTS_KEPT = "agreements kept"
NOT_RUNNING = "dataspace not running"
PUBLISH_FAILED = "EDC publish failed"
UNPUBLISH_FAILED = "EDC unpublish failed"
OLD_OFFER_KEPT = "old offer not withdrawn"
# ``unpublish_node`` outcomes other than ``deleted``.
UNPUBLISH_REASONS = {
    "referenced": AGREEMENTS_KEPT,
    "absent": NOT_PUBLISHED,
    "elsewhere": OWNED_ELSEWHERE,
}

# The classes a dataspace offers and its callback serves: assets and their
# data, the frontend's publish dialog's list (FE-35). Subclasses count as the
# class mapping loads them: ``AbstractAssetProperty`` covers DatabaseProperty,
# TimeseriesProperty, StreamingProperty, S3ObjectProperty, File,
# PropertyCollection and AIInferenceProperty. Never a Connection (its settings
# name credentials), a dataspace, an AI deployment or the graph root (B8.3).
PUBLISHABLE_CLASSES = (AbstractAsset, AbstractAssetProperty)


class NotPublishable(ValueError):
    """A node of a class a dataspace does not offer (``PUBLISHABLE_CLASSES``)."""


def is_publishable(node: Any) -> bool:
    """True if ``node`` (as loaded) is of a class a dataspace offers."""
    return isinstance(node, PUBLISHABLE_CLASSES)


class DataspaceConnector(Connector):
    """EDC dataspace connector.

    Parameters:
        endpoint: EDC Management API base URL.
        auth_type: Auth type for the EDC Management API (``"tokenbased"``).
        auth_key: Resolved API key for the EDC Management API.
        sindit_api_base_url: Public URL where SINDIT's REST API is reachable
            from the EDC data plane.
        uri: Identifier for this connector instance (the URI of the
            ``DataspaceManagement`` KG node).
        kg_connector: SINDIT KG connector for status updates.
    """

    id: str = "dataspace"

    def __init__(
        self,
        endpoint: str,
        auth_type: str | None = "tokenbased",
        auth_key: str | None = None,
        sindit_api_base_url: str | None = None,
        sindit_workspace_uri: str | None = None,
        sindit_callback_key: str | None = None,
        uri: str | None = None,
        kg_connector: SINDITKGConnector | None = None,
    ) -> None:
        super().__init__()
        if not endpoint:
            raise ValueError("endpoint is required for DataspaceConnector")
        if not sindit_api_base_url:
            raise ValueError("sindit_api_base_url is required for DataspaceConnector")
        self.uri = uri or endpoint
        self.kg_connector = kg_connector
        self.sindit_api_base_url = sindit_api_base_url.rstrip("/")
        # Named-graph URI for the workspace whose nodes are published here.
        # Stored on the connector so the callback endpoint can look it up
        # from the in-memory registry without touching the KG.
        self.sindit_workspace_uri = sindit_workspace_uri
        # Static API key sent by the EDC data plane as ``X-Api-Key``.
        self.__sindit_callback_key = sindit_callback_key
        self.client = EDCManagementClient(
            endpoint=endpoint,
            auth_type=auth_type,
            auth_key=auth_key,
        )
        # Whether the last ``sync`` did everything it set out to do; False
        # after any EDC or knowledge-graph error it logged (BE-21).
        self.last_sync_complete = False

    # ------------------------------------------------------------------ status

    def update_connection_status(self, is_connected: bool) -> None:
        """Persist health status onto ``DataspaceManagement.isActive``:
        only that value, in one update that replaces every stored value and
        writes nothing if the dataspace is not stored, so a published list
        or an edit saved meanwhile is kept (BE-23)."""
        self.is_connected = is_connected
        try:
            self.kg_connector.set_node_flag(
                self.uri,
                DataspaceManagement.CLASS_URI,
                DataspaceManagement.mapping["isActive"],
                is_connected,
            )
        except Exception as e:  # noqa: BLE001
            log_error(
                "Failed to persist isActive=%s on dataspace %s",
                e,
                is_connected,
                node_ref(self.uri),
                level=logging.WARNING,
            )

    # --------------------------------------------------------------- lifecycle

    def start(self, **kwargs) -> None:
        """Verify EDC reachability and ensure the public policy exists."""
        no_status = kwargs.get("no_update_connection_status", False)
        try:
            healthy = self.client.health_check()
            if not healthy:
                logger.error("Dataspace EDC %s is not reachable", node_ref(self.uri))
                if not no_status:
                    self.update_connection_status(False)
                return

            self.client.create_policy_definition(build_default_public_policy())

            self.is_connected = True
            if not no_status:
                self.update_connection_status(True)
            logger.info("Dataspace connector %s started", node_ref(self.uri))
        except EDCManagementClientError as e:
            log_error("Failed to start dataspace connector %s", e, node_ref(self.uri))
            if not no_status:
                self.update_connection_status(False)

    def stop(self, **kwargs) -> None:
        no_status = kwargs.get("no_update_connection_status", False)
        self.is_connected = False
        if not no_status:
            self.update_connection_status(False)
        logger.info("Dataspace connector %s stopped", node_ref(self.uri))

    # --------------------------------------------------------------- auth/token

    def validate_callback_key(self, key: str | None) -> bool:
        """Return True if ``key`` matches the configured callback API key.

        Uses a constant-time comparison to prevent timing attacks.
        Raises :class:`ValueError` if no callback key is configured.
        """
        import hmac

        if not self.__sindit_callback_key:
            raise ValueError(
                f"No sinditCallbackKeyPath configured for dataspace {self.uri}"
            )
        if not key:
            return False
        return hmac.compare_digest(self.__sindit_callback_key, key)

    # --------------------------------------------------------------- publish

    def publish_node(self, node: Any) -> str:
        """Upsert the asset and ensure its contract definition exists.

        The callback API key is inlined into the data address as ``authCode``
        so the EDC data plane can authenticate to the dedicated
        ``GET /dataspace/node`` callback endpoint.

        The asset id includes this dataspace node and its workspace
        (:func:`edc_asset_id`). An existing asset with that id is updated only
        if it was published by this dataspace node in this workspace;
        otherwise ``EDCAssetOwnedElsewhere`` is raised (BE-15). A connector
        without a workspace publishes nothing (``ValueError``), nor does a
        node of a class not in ``PUBLISHABLE_CLASSES`` (``NotPublishable``).
        """
        if not self.sindit_workspace_uri:
            raise ValueError(
                f"Dataspace {self.uri} has no workspace; its EDC ids would be "
                "shared with other workspaces"
            )
        if not is_publishable(node):
            raise NotPublishable(f"Node of class {type(node).__name__}")
        asset_payload = build_http_asset(
            node,
            sindit_api_base_url=self.sindit_api_base_url,
            dataspace_uri=self.uri,
            workspace_uri=self.sindit_workspace_uri,
            callback_api_key=self.__sindit_callback_key,
        )
        asset_id = self.client.create_asset(
            asset_payload, may_replace=self._published_here
        )
        self.client.create_contract_definition(
            build_contract_definition(asset_id, DEFAULT_PUBLIC_POLICY_ID)
        )
        logger.info(
            "Published SINDIT node %s as EDC asset %s on dataspace %s",
            node_ref(getattr(node, "uri", node)),
            id_for_log(asset_id),
            node_ref(self.uri),
        )
        return asset_id

    def _asset_id(self, node_uri: str) -> str:
        return edc_asset_id(node_uri, self.uri, self.sindit_workspace_uri)

    def _published_here(self, asset: Any) -> bool:
        """True if ``asset`` was published by this dataspace node in this
        workspace (an asset without a workspace does not count)."""
        return asset_belongs_to(asset, self.uri, self.sindit_workspace_uri, strict=True)

    def unpublish_node(self, node_uri: str) -> str:
        """Withdraw the offers of ``node_uri`` that this dataspace node
        published in this workspace, under the current id and the id before
        decision 4 (an offer a failed move left there): the contract
        definition, then the asset unless a contract agreement references it
        (agreements are never deleted, decision 11, BE-73). Returns
        ``referenced`` if an asset is kept for its agreements (no longer
        offered), else ``deleted`` if one was deleted, else the current id's
        ``absent`` (no asset, or gone meanwhile) or ``elsewhere`` (an asset
        with its id that another dataspace or workspace published, left
        alone). Both ids are tried; then a failed EDC request raises
        ``EDCManagementClientError``."""
        outcomes, error = self._unpublish_both(node_uri)
        if error is not None:
            raise error
        for outcome in ("referenced", "deleted"):
            if outcome in outcomes:
                return outcome
        return outcomes[0]

    def _unpublish_both(
        self, node_uri: str
    ) -> tuple[list[str | None], Exception | None]:
        """Withdraw the offers of ``node_uri`` under the current id, then the
        old one (``unpublish_node``). Returns the outcome of each id that
        did not fail (the old id's ``None`` if it has no offer here) and the
        first error."""
        outcomes: list[str | None] = []
        error: Exception | None = None
        for withdraw in (self._unpublish_current, self._unpublish_old):
            try:
                outcomes.append(withdraw(node_uri))
            except Exception as e:  # noqa: BLE001 - the other id is still tried
                error = error or e
        return outcomes, error

    def _unpublish_old(self, node_uri: str) -> str | None:
        """Withdraw this dataspace node's offer of ``node_uri`` under its id
        before decision 4, if there is one in this workspace; None if not."""
        legacy_id = legacy_edc_asset_id(node_uri)
        existing = self.client.get_asset(legacy_id)
        if (
            existing is None
            or not self._published_here(existing)
            or not is_legacy_asset(existing)
        ):
            return None
        outcome = self._withdraw_asset(legacy_id)
        logger.info(
            "Dataspace %s: old EDC asset %s withdrawn (%s)",
            node_ref(self.uri),
            id_for_log(legacy_id),
            outcome,
        )
        return outcome

    def _unpublish_current(self, node_uri: str) -> str:
        asset_id = self._asset_id(node_uri)
        existing = self.client.get_asset(asset_id)
        if existing is None or not self._published_here(existing):
            logger.info(
                "Not unpublishing %s from dataspace %s: EDC asset %s is %s",
                node_ref(node_uri),
                node_ref(self.uri),
                id_for_log(asset_id),
                "absent" if existing is None else "published elsewhere",
            )
            return "absent" if existing is None else "elsewhere"
        outcome = self._withdraw_asset(asset_id)
        logger.info(
            "Unpublished SINDIT node %s from dataspace %s (asset=%s, %s)",
            node_ref(node_uri),
            node_ref(self.uri),
            id_for_log(asset_id),
            outcome,
        )
        return outcome

    def _withdraw_asset(self, asset_id: str) -> str:
        """Delete the contract definition of ``asset_id`` (strictly), then
        the asset unless a contract agreement references it; never deletes
        agreements (decision 11). Returns the asset's outcome (``deleted``,
        ``absent``, ``referenced``); raises ``EDCManagementClientError``."""
        self.client.delete_contract_definition(
            contract_definition_id_for(asset_id), strict=True
        )
        outcome = self.client.delete_asset_unless_agreed(asset_id)
        if outcome == "referenced":
            logger.info(
                "Dataspace %s: kept EDC asset %s for its contract agreements; "
                "it is no longer offered",
                node_ref(self.uri),
                id_for_log(asset_id),
            )
        return outcome

    def withdraw_offers(self, node_uris: Iterable[str]) -> list[str]:
        """Withdraw this dataspace node's offers of ``node_uris`` in this
        workspace, under the current ids and the ids before decision 4 (for
        a dataspace that is deleted, BE-20). Offers published by another
        dataspace node or workspace are left alone, and contract agreements
        are never deleted: an asset one references is kept, no longer
        offered (decision 11). Returns the URIs whose offers may
        still be in the EDC because an EDC request failed."""
        failed = []
        for node_uri in node_uris:
            try:
                self.unpublish_node(node_uri)
            except Exception as e:  # noqa: BLE001
                log_error(
                    "Dataspace %s: offer of %s not withdrawn",
                    e,
                    node_ref(self.uri),
                    node_ref(node_uri),
                )
                failed.append(node_uri)
        return failed

    # ------------------------------------------------------------------- sync

    def _ensure_public_policy(self) -> bool:
        """Idempotently (re)create the SINDIT public policy in the EDC.

        Contract definitions reference ``sindit-public-policy`` by id; if the
        policy is missing, EDC will silently drop the bound assets from
        catalog responses (point-to-point and federated alike). The launchers
        use in-memory EDC stores, so the policy does not survive an EDC
        restart - and ``sync`` is the path used by the periodic refresh loop
        and ``POST /dataspace/sync``, neither of which goes through
        ``start()``. Calling this here makes catalog visibility self-healing
        across EDC restarts.
        """
        try:
            self.client.create_policy_definition(build_default_public_policy())
        except EDCManagementClientError as e:
            log_error(
                "Failed to (re)create public policy on dataspace %s",
                e,
                node_ref(self.uri),
                level=logging.WARNING,
            )
            return False
        return True

    def sync(self, dataspace_node: Any) -> dict[str, Any]:
        """Reconcile the EDC catalog with ``dataspace_node.dataspaceAssets``.

        - Re-asserts the public policy (in case the EDC was restarted and
          lost its in-memory store).
        - Re-publishes every locally listed node (the static API key never
          changes so this mainly serves to reconcile the EDC catalog).
        - Removes any asset this node published in this workspace (read
          again by id) in the EDC that isn't listed: its contract definition,
          then the asset unless a contract agreement references it
          (agreements are never deleted, decision 11).
        - Moves offers published under the id scheme before decision 4
          (:func:`legacy_edc_asset_id`) to the current ids: once a listed
          node is published under its current id, its old asset (read by id)
          loses its contract definition and is deleted, unless a contract
          agreement references it: then it is kept, so the agreement still
          works. Old assets of nodes no longer listed are removed the same
          way. Only old assets whose data address names this dataspace node
          and this workspace are touched; others (also those without a
          workspace) are left. Nothing is done twice, so every sync can run
          it (see docs/api.md, "Dataspace offers").
        - A listed node of a class not in ``PUBLISHABLE_CLASSES`` (or one
          the node model cannot load) is not published: its offers under
          both ids are withdrawn as an unlisted node's are, and it stays
          listed (B8.3).
        A connector without a workspace changes nothing (``ValueError``).
        Returns a summary for the API response: counts, and in ``failed``
        the reason per node URI whose offer is not as listed (a listed node
        ``not found``, ``not publishable``, ``owned by another dataspace or
        workspace``, ``EDC publish failed``, ``old offer not withdrawn``; an
        unlisted node ``agreements kept`` or ``EDC unpublish failed``, as is
        a listed node that is not publishable whose withdrawal failed).
        Errors are logged and leave ``last_sync_complete`` False (an asset
        that another dataspace or workspace owns does not: syncing again
        cannot change it).
        """
        if not self.sindit_workspace_uri:
            raise ValueError(
                f"Dataspace {self.uri} has no workspace; not syncing its EDC"
            )
        self.last_sync_complete = False
        complete = self._ensure_public_policy()

        local_uris = _extract_node_uris(
            getattr(dataspace_node, "dataspaceAssets", None)
        )
        local_asset_ids = {self._asset_id(u): u for u in local_uris}
        legacy_asset_ids = {legacy_edc_asset_id(u): u for u in local_uris}

        # Inventory of what's currently in EDC under our prefix.
        try:
            remote_assets = self.client.list_assets()
        except EDCManagementClientError as e:
            log_error("Failed to list assets during sync of %s", e, node_ref(self.uri))
            remote_assets = []
            complete = False
        # Only assets this node published: other SINDIT dataspace nodes (e.g. in
        # other workspaces) may share the same EDC and use the same id prefix.
        remote = {
            a["@id"]: a
            for a in remote_assets
            if asset_belongs_to(a, self.uri, self.sindit_workspace_uri)
        }
        remote_ids = set(remote)

        # Always re-publish every locally listed node to keep the EDC catalog
        # in sync with the KG. EDC's create-asset upsert (409 -> PUT) makes this safe.
        published = 0
        failed: dict[str, str] = {}
        published_uris: set[str] = set()
        not_publishable: list[str] = []
        for asset_id, node_uri in local_asset_ids.items():
            try:
                node = (
                    self.kg_connector.load_node_by_uri(node_uri)
                    if self.kg_connector
                    else None
                )
                if node is None:
                    logger.warning(
                        "Skipping publish of %s: node not found in KG",
                        node_ref(node_uri),
                    )
                    failed[node_uri] = NOT_FOUND
                    continue
                if not is_publishable(node):
                    not_publishable.append(node_uri)
                    continue
                self.publish_node(node)
                published += 1
                published_uris.add(node_uri)
            except NodeNotFound as e:
                # Listed, but no longer stored (the loader raises this).
                log_error("Failed to publish %s during sync", e, node_ref(node_uri))
                failed[node_uri] = NOT_FOUND
                complete = False
            except UnknownNodeClass:
                # Stored, but of a class the node model cannot load.
                not_publishable.append(node_uri)
            except EDCAssetOwnedElsewhere as e:
                log_error("Failed to publish %s during sync", e, node_ref(node_uri))
                failed[node_uri] = OWNED_ELSEWHERE
            except Exception as e:
                log_error("Failed to publish %s during sync", e, node_ref(node_uri))
                failed[node_uri] = PUBLISH_FAILED
                complete = False

        # Old ids of listed nodes are read by id, not from the inventory
        # (which may have failed); a node's old offer goes only once its
        # current one is published.
        for legacy_id, node_uri in legacy_asset_ids.items():
            if node_uri not in published_uris or legacy_id in local_asset_ids:
                continue
            try:
                existing = self.client.get_asset(legacy_id)
            except EDCManagementClientError as e:
                log_error("Failed to read old EDC asset %s", e, id_for_log(legacy_id))
                failed[node_uri] = OLD_OFFER_KEPT
                complete = False
                continue
            if self._published_here(existing) and is_legacy_asset(existing):
                if self._retire_legacy_asset(legacy_id, node_uri) is None:
                    failed[node_uri] = OLD_OFFER_KEPT
                    complete = False

        removed = 0
        # Listed from before, of a class no dataspace offers (B8.3): withdrawn
        # as an unlisted node's offer is, by id; it stays listed.
        for node_uri in not_publishable:
            outcomes, error = self._unpublish_both(node_uri)
            # Each id's asset deleted counts, also when the other id failed.
            removed += outcomes.count("deleted")
            if error is not None:
                log_error(
                    "Failed to withdraw the offer of %s", error, node_ref(node_uri)
                )
                failed[node_uri] = UNPUBLISH_FAILED
                complete = False
            else:
                failed[node_uri] = NOT_PUBLISHABLE

        for asset_id in remote_ids - set(local_asset_ids) - set(legacy_asset_ids):
            # Read again by id: only an offer this dataspace node published in
            # this workspace, as it is now, is withdrawn (an inventory record
            # can be stale, and one without a workspace does not count).
            try:
                current = self.client.get_asset(asset_id)
            except EDCManagementClientError as e:
                log_error("Failed to read orphan asset %s", e, id_for_log(asset_id))
                # Named only if the inventory record is this workspace's: one
                # without a workspace may be another's (its URI not shown).
                if self._published_here(remote[asset_id]):
                    _note(failed, asset_node_uri(remote[asset_id]), UNPUBLISH_FAILED)
                complete = False
                continue
            if current is None or not self._published_here(current):
                continue
            node_uri = asset_node_uri(current)
            if is_legacy_asset(current):
                # Old offer of a node no longer listed.
                outcome = self._retire_legacy_asset(asset_id, None)
            else:
                try:
                    # Contract definition, then the asset unless an agreement
                    # references it (decision 11, BE-73).
                    outcome = self._withdraw_asset(asset_id)
                except EDCManagementClientError as e:
                    log_error(
                        "Failed to remove orphan asset %s", e, id_for_log(asset_id)
                    )
                    outcome = None
            removed += outcome == "deleted"
            if outcome is None:
                _note(failed, node_uri, UNPUBLISH_FAILED)
                complete = False
            elif outcome == "referenced":
                _note(failed, node_uri, AGREEMENTS_KEPT)

        summary = {
            "local": len(local_asset_ids),
            "remote": len(remote_ids),
            "published": published,
            "removed": removed,
        }
        # Counts only: the reasons name node URIs.
        logger.info(
            "Dataspace %s sync: %s, %d failed", node_ref(self.uri), summary, len(failed)
        )
        self.last_sync_complete = complete
        return {**summary, "failed": failed}

    def _retire_legacy_asset(self, asset_id: str, node_uri: str | None) -> str | None:
        """Remove an offer under its pre-decision-4 id: its contract
        definition, then the asset unless a contract agreement references it
        (agreements are never deleted, decision 11). Returns the asset's
        outcome (``deleted``, ``absent``, ``referenced``), or None if the EDC
        failed: then the asset stays and the next sync tries again."""
        try:
            outcome = self._withdraw_asset(asset_id)
        except EDCManagementClientError as e:
            log_error(
                "Dataspace %s: moving old EDC asset %s is incomplete, retried "
                "on the next sync",
                e,
                node_ref(self.uri),
                id_for_log(asset_id),
            )
            return None
        if outcome != "referenced":  # a kept asset is logged when kept
            logger.info(
                "Dataspace %s: old EDC asset %s %s (now %s)",
                node_ref(self.uri),
                id_for_log(asset_id),
                outcome,
                self._asset_id(node_uri) if node_uri else "not listed",
            )
        return outcome


def _note(failed: dict[str, str], node_uri: str | None, reason: str) -> None:
    """Record why the offer of an unlisted node is still in the EDC. A node
    may have offers under two ids (current and old): an EDC failure is
    reported over ``agreements kept``."""
    if node_uri is not None and failed.get(node_uri) != UNPUBLISH_FAILED:
        failed[node_uri] = reason


def _extract_node_uris(dataspace_assets: Iterable[Any] | None) -> list[str]:
    """Return the list of node URIs from a ``dataspaceAssets`` list."""
    if not dataspace_assets:
        return []
    uris: list[str] = []
    for item in dataspace_assets:
        uri = getattr(item, "uri", None) or item
        if uri is None:
            continue
        uri = str(uri)
        if uri:
            uris.append(uri)
    return uris


class DataspaceConnectorBuilder(ObjectBuilder):
    """Factory builder so DataspaceConnectors can be created via the registry."""

    def build(
        self,
        endpoint: str | None = None,
        auth_type: str | None = "tokenbased",
        auth_key: str | None = None,
        sindit_api_base_url: str | None = None,
        uri: str | None = None,
        kg_connector: SINDITKGConnector | None = None,
        sindit_workspace_uri: str | None = None,
        **_: Any,
    ) -> DataspaceConnector:
        return DataspaceConnector(
            endpoint=endpoint,
            auth_type=auth_type,
            auth_key=auth_key,
            sindit_api_base_url=sindit_api_base_url,
            sindit_workspace_uri=sindit_workspace_uri,
            uri=uri,
            kg_connector=kg_connector,
        )


connector_factory.register_builder(DataspaceConnector.id, DataspaceConnectorBuilder())
