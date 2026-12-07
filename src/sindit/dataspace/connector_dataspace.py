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
    build_contract_definition,
    build_default_public_policy,
    build_http_asset,
    contract_definition_id_for,
    edc_asset_id,
    is_legacy_asset,
    legacy_edc_asset_id,
)
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util.log import logger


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
        """Persist health status onto ``DataspaceManagement.isActive``.

        Mirrors the base-class helper for ``Connection``/``isConnected``:
        load the full node, mutate the status field, and call ``save_node``.
        ``save_node`` deletes every triple for the subject (``?s ?p ?o``)
        before re-inserting the serialized graph, so any pre-existing
        duplicate ``isActive`` triples in the graph get collapsed back to a
        single value.

        ``DataspaceManagement`` is not part of ``NodeURIClassMapping``
        (which is what the base class' ``load_node_by_uri`` uses by default),
        so we go through :meth:`SINDITKGConnector.get_dataspace_node_by_uri`
        which wires the right ``DataspaceURIClassMapping``.
        """
        self.is_connected = is_connected
        try:
            node = self.kg_connector.get_dataspace_node_by_uri(self.uri)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "Failed to load dataspace %s for status update: %s", self.uri, e
            )
            return
        if node is None:
            logger.warning(
                "Dataspace %s not found in KG; skipping isActive update", self.uri
            )
            return
        node.isActive = bool(is_connected)
        try:
            self.kg_connector.save_node(node)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "Failed to persist isActive=%s on dataspace %s: %s",
                is_connected,
                self.uri,
                e,
            )

    # --------------------------------------------------------------- lifecycle

    def start(self, **kwargs) -> None:
        """Verify EDC reachability and ensure the public policy exists."""
        no_status = kwargs.get("no_update_connection_status", False)
        try:
            healthy = self.client.health_check()
            if not healthy:
                logger.error("Dataspace EDC %s is not reachable", self.uri)
                if not no_status:
                    self.update_connection_status(False)
                return

            self.client.create_policy_definition(build_default_public_policy())

            self.is_connected = True
            if not no_status:
                self.update_connection_status(True)
            logger.info("Dataspace connector %s started", self.uri)
        except EDCManagementClientError as e:
            logger.error("Failed to start dataspace connector %s: %s", self.uri, e)
            if not no_status:
                self.update_connection_status(False)

    def stop(self, **kwargs) -> None:
        no_status = kwargs.get("no_update_connection_status", False)
        self.is_connected = False
        if not no_status:
            self.update_connection_status(False)
        logger.info("Dataspace connector %s stopped", self.uri)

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
        without a workspace publishes nothing (``ValueError``).
        """
        if not self.sindit_workspace_uri:
            raise ValueError(
                f"Dataspace {self.uri} has no workspace; its EDC ids would be "
                "shared with other workspaces"
            )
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
            getattr(node, "uri", node),
            asset_id,
            self.uri,
        )
        return asset_id

    def _asset_id(self, node_uri: str) -> str:
        return edc_asset_id(node_uri, self.uri, self.sindit_workspace_uri)

    def _published_here(self, asset: Any) -> bool:
        """True if ``asset`` was published by this dataspace node in this
        workspace (an asset without a workspace does not count)."""
        return asset_belongs_to(asset, self.uri, self.sindit_workspace_uri, strict=True)

    def unpublish_node(self, node_uri: str, keep_agreements: bool = False) -> bool:
        """Delete the offer of ``node_uri`` if this dataspace node published
        it in this workspace; an asset with its id that anyone else
        published, or none, is left alone (False).

        With ``keep_agreements``, contract agreements are never deleted: an
        asset one references keeps existing without its contract definition
        (no longer offered; False), and a failed contract-definition delete
        raises ``EDCManagementClientError``."""
        asset_id = self._asset_id(node_uri)
        existing = self.client.get_asset(asset_id)
        if existing is None or not self._published_here(existing):
            logger.info(
                "Not unpublishing %s from dataspace %s: EDC asset %s is %s",
                node_uri,
                self.uri,
                asset_id,
                "absent" if existing is None else "published elsewhere",
            )
            return False
        cd_id = contract_definition_id_for(asset_id)
        if keep_agreements:
            cd_deleted = self.client.delete_contract_definition(cd_id, strict=True)
            outcome = self.client.delete_asset_unless_agreed(asset_id)
            asset_deleted = outcome == "deleted"
        else:
            cd_deleted = self.client.delete_contract_definition(cd_id)
            asset_deleted = self.client.delete_asset(asset_id)
        logger.info(
            "Unpublished SINDIT node %s " "(asset=%s, cd_deleted=%s, asset_deleted=%s)",
            node_uri,
            asset_id,
            cd_deleted,
            asset_deleted,
        )
        return asset_deleted

    def withdraw_offers(self, node_uris: Iterable[str]) -> list[str]:
        """Withdraw this dataspace node's offers of ``node_uris`` in this
        workspace, under the current ids and the ids before decision 4 (for
        a dataspace that is deleted, BE-20). Offers published by another
        dataspace node or workspace are left alone, and contract agreements
        are never deleted: an asset one references is kept, no longer
        offered (decision 11 is open). Returns the URIs whose offers may
        still be in the EDC because an EDC request failed."""
        failed = []
        for node_uri in node_uris:
            try:
                self.unpublish_node(node_uri, keep_agreements=True)
                legacy_id = legacy_edc_asset_id(node_uri)
                existing = self.client.get_asset(legacy_id)
                if (
                    existing is not None
                    and self._published_here(existing)
                    and is_legacy_asset(existing)
                    and self._retire_legacy_asset(legacy_id, None) is None
                ):
                    failed.append(node_uri)
            except Exception as e:  # noqa: BLE001
                logger.error(
                    "Dataspace %s: offer of %s not withdrawn: %s",
                    self.uri,
                    node_uri,
                    e,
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
            logger.warning(
                "Failed to (re)create public policy on dataspace %s: %s",
                self.uri,
                e,
            )
            return False
        return True

    def sync(self, dataspace_node: Any) -> dict[str, int]:
        """Reconcile the EDC catalog with ``dataspace_node.dataspaceAssets``.

        - Re-asserts the public policy (in case the EDC was restarted and
          lost its in-memory store).
        - Re-publishes every locally listed node (the static API key never
          changes so this mainly serves to reconcile the EDC catalog).
        - Removes any SINDIT-prefixed asset in the EDC that isn't listed.
        - Moves offers published under the id scheme before decision 4
          (:func:`legacy_edc_asset_id`) to the current ids: once a listed
          node is published under its current id, its old asset (read by id)
          loses its contract definition and is deleted, unless a contract
          agreement references it: then it is kept, so the agreement still
          works. Old assets of nodes no longer listed are removed the same
          way. Only old assets whose data address names this dataspace node
          and this workspace are touched; others (also those without a
          workspace) are left. Nothing is done twice, so every sync can run
          it (see README, "Dataspace offers").
        A connector without a workspace changes nothing (``ValueError``).
        Returns a small summary dict for logging / API responses; errors are
        logged and leave ``last_sync_complete`` False (an asset that another
        dataspace or workspace owns does not: syncing again cannot change it).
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
            logger.error("Failed to list assets during sync of %s: %s", self.uri, e)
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
        published_uris: set[str] = set()
        for asset_id, node_uri in local_asset_ids.items():
            try:
                node = (
                    self.kg_connector.load_node_by_uri(node_uri)
                    if self.kg_connector
                    else None
                )
                if node is None:
                    logger.warning(
                        "Skipping publish of %s: node not found in KG", node_uri
                    )
                    continue
                self.publish_node(node)
                published += 1
                published_uris.add(node_uri)
            except EDCAssetOwnedElsewhere as e:
                logger.error("Failed to publish %s during sync: %s", node_uri, e)
            except Exception as e:
                logger.error("Failed to publish %s during sync: %s", node_uri, e)
                complete = False

        # Old ids of listed nodes are read by id, not from the inventory
        # (which may be one page only); a node's old offer goes only once its
        # current one is published.
        for legacy_id, node_uri in legacy_asset_ids.items():
            if node_uri not in published_uris or legacy_id in local_asset_ids:
                continue
            try:
                existing = self.client.get_asset(legacy_id)
            except EDCManagementClientError as e:
                logger.error("Failed to read old EDC asset %s: %s", legacy_id, e)
                complete = False
                continue
            if self._published_here(existing) and is_legacy_asset(existing):
                if self._retire_legacy_asset(legacy_id, node_uri) is None:
                    complete = False

        removed = 0
        for asset_id in remote_ids - set(local_asset_ids) - set(legacy_asset_ids):
            asset = remote[asset_id]
            if is_legacy_asset(asset):
                # Old offer of a node no longer listed: never delete its
                # agreements, and only with a verified owner.
                if self._published_here(asset):
                    outcome = self._retire_legacy_asset(asset_id, None)
                    removed += outcome == "deleted"
                    complete = complete and outcome is not None
                continue
            try:
                self.client.delete_contract_definition(
                    contract_definition_id_for(asset_id)
                )
                if self.client.delete_asset(asset_id):
                    removed += 1
            except EDCManagementClientError as e:
                logger.error("Failed to remove orphan asset %s: %s", asset_id, e)
                complete = False

        summary = {
            "local": len(local_asset_ids),
            "remote": len(remote_ids),
            "published": published,
            "removed": removed,
        }
        logger.info("Dataspace %s sync: %s", self.uri, summary)
        self.last_sync_complete = complete
        return summary

    def _retire_legacy_asset(self, asset_id: str, node_uri: str | None) -> str | None:
        """Remove an offer under its pre-decision-4 id: its contract
        definition, then the asset unless a contract agreement references it
        (agreements are never deleted here; decision 11 is open). Returns the
        asset's outcome (``deleted``, ``absent``, ``referenced``), or None if
        the EDC failed: then the asset stays and the next sync tries again."""
        try:
            self.client.delete_contract_definition(
                contract_definition_id_for(asset_id), strict=True
            )
            outcome = self.client.delete_asset_unless_agreed(asset_id)
        except EDCManagementClientError as e:
            logger.error(
                "Dataspace %s: moving old EDC asset %s is incomplete, retried "
                "on the next sync: %s",
                self.uri,
                asset_id,
                e,
            )
            return None
        if outcome == "referenced":
            logger.info(
                "Dataspace %s: kept old EDC asset %s for its contract "
                "agreements; it is no longer offered",
                self.uri,
                asset_id,
            )
        else:
            logger.info(
                "Dataspace %s: old EDC asset %s %s (now %s)",
                self.uri,
                asset_id,
                outcome,
                self._asset_id(node_uri) if node_uri else "not listed",
            )
        return outcome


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
