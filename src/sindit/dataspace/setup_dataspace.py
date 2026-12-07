"""Lifecycle and registry for :class:`DataspaceConnector` instances.

Mirrors the shape of :mod:`sindit.connectors.setup_connectors` but only
handles ``DataspaceManagement`` KG nodes. Publishing of individual SINDIT
nodes is driven explicitly by the ``/dataspace/publish`` API and reconciled
by ``/dataspace/sync``; only :func:`dataspaces_listing_node` and
:func:`unpublish_node_from_dataspaces` are hooked into ``api/kg_endpoints.py``
(on DELETE) to avoid leaving dangling EDC assets when their backing SINDIT
node is removed.
"""

from __future__ import annotations

import threading

from sindit.dataspace.connector_dataspace import DataspaceConnector
from sindit.initialize_vault import (
    UnresolvedSecret,
    require_vault_owner,
    resolve_user_secret,
)
from sindit.knowledge_graph.dataspace_model import DataspaceManagement
from sindit.knowledge_graph.kg_connector import NodeNotFound, SINDITKGConnector
from sindit.util.log import logger

# Active dataspace connectors keyed by ``"<workspace_uri>::<node_uri>"``.
# The composite key is required because different users / workspaces may create
# ``DataspaceManagement`` nodes that share the same URI (they live in separate
# named graphs, so the KG does not enforce global uniqueness).
dataspace_connectors: dict[str, DataspaceConnector] = {}

# Set of workspace URIs whose ``DataspaceManagement`` nodes have been loaded
# into the registry at least once. Used by ``load_dataspaces_for_current_graph``
# to skip redundant KG round-trips on every authenticated request.
_initialized_workspaces: set[str] = set()


def _connector_key(workspace_uri: str, node_uri: str) -> str:
    """Composite registry key: ``<workspace_uri>::<node_uri>``."""
    return f"{workspace_uri}::{node_uri}"


_lock = threading.Lock()


# --------------------------------------------------------------------- helpers


def _build_connector_from_node(
    node: DataspaceManagement,
    username: str | None,
    kg_connector: SINDITKGConnector,
) -> DataspaceConnector | None:
    """Instantiate a :class:`DataspaceConnector` from the KG node alone.

    All connection parameters live on the ``DataspaceManagement`` node itself
    so the same SINDIT instance can talk to multiple dataspaces with
    different EDC endpoints, service users and SINDIT base URLs.

    Key paths are resolved in the vault of ``username`` (the node's owner)
    only, never in the global vault (BE-06). A key path that is set but not
    in that vault builds nothing (``None``), so the EDC is not contacted
    without its key; a missing ``username`` raises ``VaultOwnerRequired``.
    The connector reads and writes through ``kg_connector``, bound to the
    node's workspace.
    """
    require_vault_owner(username)
    if node is None or not getattr(node, "endpoint", None):
        return None

    sindit_api_base_url = (
        str(node.sinditApiBaseUrl) if getattr(node, "sinditApiBaseUrl", None) else None
    )
    if not sindit_api_base_url:
        logger.error(
            "Dataspace %s is missing sinditApiBaseUrl; cannot build connector",
            node.uri,
        )
        return None

    try:
        auth_key = resolve_user_secret(
            username, getattr(node, "authenticationKeyPath", None)
        )
        callback_key = resolve_user_secret(
            username, getattr(node, "sinditCallbackKeyPath", None)
        )
    except UnresolvedSecret as e:
        logger.error("Dataspace %s not started: %s", node.uri, e)
        return None
    workspace_uri = kg_connector.get_graph_uri()

    return DataspaceConnector(
        endpoint=str(node.endpoint),
        auth_type=str(node.authenticationType) if node.authenticationType else None,
        auth_key=auth_key,
        sindit_api_base_url=sindit_api_base_url,
        sindit_workspace_uri=workspace_uri,
        sindit_callback_key=callback_key,
        uri=str(node.uri),
        # Bound to its own workspace: its sync and status writes must not
        # follow the graph of whatever request ran last (BE-01).
        kg_connector=kg_connector,
    )


def _mark_inactive(node_uri: str, workspace_kg: SINDITKGConnector) -> None:
    """Persist ``isActive = False`` on the dataspace node in its workspace."""
    try:
        stored = workspace_kg.get_dataspace_node_by_uri(node_uri)
        if isinstance(stored, DataspaceManagement):
            stored.isActive = False
            workspace_kg.save_node(stored)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to mark dataspace %s inactive: %s", node_uri, e)


# --------------------------------------------------------------------- update


def update_dataspace_node(
    node: DataspaceManagement,
    replace: bool = True,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
) -> DataspaceConnector | None:
    """Create / refresh the connector for ``node`` and run an initial sync.

    ``username`` is the node's owner, whose vault holds its key paths; it is
    required (``VaultOwnerRequired`` otherwise), even when an existing
    connector would be returned. ``kg_connector`` is bound to the node's
    workspace, required: the node's workspace is that graph, whatever the
    node says, and the connector reads and writes through it (BE-01).
    """
    require_vault_owner(username)
    if node is None:
        return None
    node_uri = str(node.uri)
    workspace_uri = kg_connector.get_graph_uri()
    node.sinditWorkspaceUri = workspace_uri
    key = _connector_key(workspace_uri, node_uri)

    with _lock:
        existing = dataspace_connectors.get(key)
        if existing is not None and not replace:
            return existing

        if existing is not None:
            try:
                existing.stop(no_update_connection_status=True)
            except Exception:  # noqa: BLE001
                pass
            dataspace_connectors.pop(key, None)

        # ``isActive`` is system-maintained (set by ``start``/``stop`` and
        # health-check), so we always build & start the connector here. The
        # actual reachability of the EDC determines the persisted status.
        connector = _build_connector_from_node(node, username, kg_connector)
        if connector is None:
            # Nothing runs for this dataspace now (the one it replaced was
            # stopped above without a status update): record it as inactive.
            _mark_inactive(node_uri, kg_connector)
            return None

        try:
            connector.start()
        except Exception as e:  # noqa: BLE001
            logger.error("Failed to start dataspace connector %s: %s", key, e)
            return None

        dataspace_connectors[key] = connector

    # Run an initial sync outside the lock to avoid blocking other updates.
    try:
        connector.sync(node)
    except Exception as e:  # noqa: BLE001
        logger.error("Initial sync of dataspace %s failed: %s", node_uri, e)

    return connector


def remove_dataspace_node(node_uri: str, workspace_uri: str | None = None) -> bool:
    """Stop the connector for ``node_uri`` and forget it.

    ``workspace_uri`` is required to build the composite registry key.  If
    omitted, falls back to a linear scan (supports callers that only have the
    node URI).
    """
    if workspace_uri is not None:
        key = _connector_key(workspace_uri, str(node_uri))
        with _lock:
            connector = dataspace_connectors.pop(key, None)
    else:
        # Fallback: scan for any connector whose underlying node URI matches.
        with _lock:
            key = next(
                (k for k, c in dataspace_connectors.items() if c.uri == str(node_uri)),
                None,
            )
            connector = dataspace_connectors.pop(key, None) if key else None
    if connector is None:
        return False
    try:
        connector.stop()
    except Exception as e:  # noqa: BLE001
        logger.warning("Error stopping dataspace connector %s: %s", node_uri, e)
    return True


# --------------------------------------------------------------------- init


def load_dataspaces_for_current_graph(
    force: bool = False,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
) -> None:
    """Load and (re)start all ``DataspaceManagement`` nodes of a workspace.

    ``kg_connector`` is bound to that workspace's graph, required (requests
    pass theirs, BE-01); the nodes are read from it.

    Skips the KG round-trip if this workspace has already been loaded, unless
    ``force=True`` (used after ``POST /dataspace/management`` to pick up a
    newly created node). A workspace whose nodes could not be read is not
    counted as loaded, so the next call tries again (BE-21).

    Safe to call on every authenticated request — the ``_initialized_workspaces``
    guard makes subsequent calls for the same workspace a cheap set-lookup.

    ``username`` is the workspace's owner, whose vault holds the nodes' key
    paths; it is required (``VaultOwnerRequired`` otherwise).
    """
    require_vault_owner(username)
    current_graph = kg_connector.get_graph_uri()
    with _workspace_lock(current_graph):
        with _lock:
            if not force and current_graph in _initialized_workspaces:
                return
        if _start_dataspaces(kg_connector, username, replace=True) is None:
            return
        with _lock:
            _initialized_workspaces.add(current_graph)


def start_missing_dataspaces(username: str, kg_connector: SINDITKGConnector) -> bool:
    """Start every dataspace of ``kg_connector``'s workspace that has no
    running connector, leaving running ones as they are (startup, BE-21).

    True when every dataspace of the workspace runs; False when its nodes
    could not be read or one of them got no connector (see
    :func:`update_dataspace_node`), so that the caller can try again later.
    A workspace whose nodes were read counts as loaded, as for
    :func:`load_dataspaces_for_current_graph`.
    """
    require_vault_owner(username)
    current_graph = kg_connector.get_graph_uri()
    with _workspace_lock(current_graph):
        not_running = _start_dataspaces(kg_connector, username, replace=False)
        if not_running is None:
            return False
        with _lock:
            _initialized_workspaces.add(current_graph)
    return not not_running


# Waits (seconds) before each further attempt of :func:`keep_starting_dataspaces`.
STARTUP_RETRY_DELAYS: tuple[float, ...] = (10, 30, 60, 120, 300, 600)


def keep_starting_dataspaces(
    username: str, kg_connector: SINDITKGConnector, *, stop: threading.Event
) -> bool:
    """Start the dataspaces of a workspace at startup, trying again after each
    of ``STARTUP_RETRY_DELAYS`` while one of them does not run (GraphDB, the
    vault or a key not there yet). Returns whether all run; gives up early
    when ``stop`` is set. Never raises: one workspace's failure must not stop
    the others (BE-21)."""
    for attempt, delay in enumerate((0, *STARTUP_RETRY_DELAYS)):
        if delay and stop.wait(delay):
            return False
        if stop.is_set():
            return False
        try:
            if start_missing_dataspaces(username, kg_connector):
                return True
        except Exception as e:  # noqa: BLE001
            logger.error("Starting dataspaces failed (attempt %d): %s", attempt + 1, e)
    logger.warning(
        "Gave up starting a workspace's dataspaces after %d attempts; a dataspace "
        "that still does not run starts when its owner saves it",
        len(STARTUP_RETRY_DELAYS) + 1,
    )
    return False


def _workspace_lock(graph_uri: str) -> threading.Lock:
    """The lock that serialises loading one workspace's dataspaces, so that
    startup and a request do not start the same dataspace twice."""
    with _lock:
        return _workspace_locks.setdefault(graph_uri, threading.Lock())


_workspace_locks: dict[str, threading.Lock] = {}


def _start_dataspaces(
    kg_connector: SINDITKGConnector, username: str, *, replace: bool
) -> list[str] | None:
    """Start the dataspaces stored in ``kg_connector``'s workspace through
    :func:`update_dataspace_node`. Returns the URIs of those left without a
    connector, or ``None`` if the nodes could not be read."""
    current_graph = kg_connector.get_graph_uri()
    try:
        nodes = kg_connector.get_all_dataspace_nodes(skip=0, limit=1000) or []
    except Exception as e:  # noqa: BLE001
        logger.error("Failed to load dataspace nodes for current graph: %s", e)
        return None

    not_running = []
    for node in nodes:
        # The workspace is the graph the node is stored in, whatever the node
        # says: nodes saved before BE-04 may name another user's workspace.
        node.sinditWorkspaceUri = current_graph
        try:
            connector = update_dataspace_node(
                node, replace=replace, username=username, kg_connector=kg_connector
            )
        except Exception as e:  # noqa: BLE001
            logger.error(
                "Failed to (re)start dataspace %s: %s", getattr(node, "uri", "?"), e
            )
            connector = None
        if connector is None:
            not_running.append(str(getattr(node, "uri", "?")))
    return not_running


# ----------------------------------------------------------------- KG hook API


def dataspaces_listing_node(
    node_uri: str, *, kg_connector: SINDITKGConnector
) -> list[str]:
    """URIs of the running dataspaces of ``kg_connector``'s workspace whose
    published list (``dataspaceAssets``) contains ``node_uri``.

    Read before the node is deleted: deleting it also removes it from those
    lists. Only running dataspaces are read (none, usually, so nothing is
    read); one that is no longer stored is left out. Any other read failure
    raises, so the caller can leave the node in place and the lists intact.
    """
    workspace_uri = kg_connector.get_graph_uri()
    with _lock:
        running = [
            c.uri
            for key, c in dataspace_connectors.items()
            if key == _connector_key(workspace_uri, c.uri)
        ]
    listing = []
    for dataspace_uri in running:
        try:
            node = kg_connector.get_dataspace_node_by_uri(dataspace_uri)
        except NodeNotFound:
            continue
        if not isinstance(node, DataspaceManagement):
            continue
        assets = getattr(node, "dataspaceAssets", None) or []
        if str(node_uri) in {str(getattr(a, "uri", a)) for a in assets}:
            listing.append(dataspace_uri)
    return listing


def unpublish_node_from_dataspaces(
    node_uri: str, dataspace_uris: list[str], *, workspace_uri: str
) -> None:
    """Best-effort unpublish of ``node_uri`` through the running connectors of
    ``dataspace_uris`` in ``workspace_uri`` only (BE-14), as listed by
    :func:`dataspaces_listing_node` before the node was deleted."""
    for dataspace_uri in dataspace_uris:
        with _lock:
            connector = dataspace_connectors.get(
                _connector_key(workspace_uri, dataspace_uri)
            )
        if connector is None:
            continue
        try:
            connector.unpublish_node(str(node_uri))
        except Exception as e:  # noqa: BLE001
            logger.error(
                "Failed to unpublish node %s from dataspace %s: %s",
                node_uri,
                dataspace_uri,
                e,
            )
