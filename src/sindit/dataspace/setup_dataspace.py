"""Lifecycle and registry for :class:`DataspaceConnector` instances.

Mirrors the shape of :mod:`sindit.connectors.setup_connectors` but only
handles ``DataspaceManagement`` KG nodes. Publishing of individual SINDIT
nodes is driven explicitly by the ``/dataspace/publish`` API and reconciled
by ``/dataspace/sync``; only :func:`dataspaces_listing_nodes` and
:func:`unpublish_node_from_dataspaces` are hooked into ``api/kg_endpoints.py``
(on DELETE) to avoid leaving dangling EDC assets when their backing SINDIT
node is removed.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from sindit.dataspace.connector_dataspace import DataspaceConnector, _extract_node_uris
from sindit.initialize_vault import (
    UnresolvedSecret,
    require_vault_owner,
    resolve_user_secret,
)
from sindit.knowledge_graph.dataspace_model import DataspaceManagement
from sindit.knowledge_graph.kg_connector import NodeNotFound, SINDITKGConnector
from sindit.util.log import log_error, logger, node_ref
from sindit.util.outbound import DestinationRefused, check_url
from sindit.util.runtime_registry import workspace_closed, workspace_gone

# Active dataspace connectors keyed by ``"<workspace_uri>::<node_uri>"``.
# The composite key is required because different users / workspaces may create
# ``DataspaceManagement`` nodes that share the same URI (they live in separate
# named graphs, so the KG does not enforce global uniqueness).
dataspace_connectors: dict[str, DataspaceConnector] = {}

# Set of workspace URIs whose ``DataspaceManagement`` nodes have all been
# started (BE-21). Used by ``load_dataspaces_for_current_graph`` to skip
# redundant KG round-trips on every authenticated request.
_initialized_workspaces: set[str] = set()

# Registry keys of connectors whose EDC was not reached, or whose initial sync
# failed, when they were started: loading tries them again (BE-21).
_incomplete: set[str] = set()

# Registry keys of dataspaces whose EDC endpoint the outbound policy refused
# (BE-69): they do not run and count as settled, so neither the startup
# retries nor the requests' loading try them again (a save or a workspace
# switch does); a callback that names no workspace is not resolved for
# their URI (``_ownership_unknown``).
_refused: set[str] = set()

# Workspaces whose dataspace list could not be read the last time, and per
# workspace the dataspaces that were listed or saved but do not run: for
# these, which workspace runs a dataspace URI is not known (BE-21).
_unlisted_workspaces: set[str] = set()
_not_started: dict[str, set[str]] = {}

# Workspaces with dataspaces left not running by a request's load, and when a
# request may try them again (``time.monotonic``).
_lazy_retry_at: dict[str, float] = {}

# Seconds before a request tries again a workspace whose dataspaces did not
# all start (a key missing from the vault would otherwise be looked up, and
# the dataspace written inactive, on every request).
LAZY_RETRY_INTERVAL = 60.0

# Dataspace nodes read per page when a workspace is loaded.
DATASPACE_PAGE_SIZE = 1000


def _connector_key(workspace_uri: str, node_uri: str) -> str:
    """Composite registry key: ``<workspace_uri>::<node_uri>``."""
    return f"{workspace_uri}::{node_uri}"


# Guards the registries above only: no I/O is done while it is held.
_lock = threading.Lock()

# One lock per dataspace (registry key): starting, replacing, syncing and
# deleting one dataspace happen one at a time, so a late start never brings
# back a deleted dataspace.
_dataspace_locks: dict[str, threading.RLock] = {}


def dataspace_ownership_unknown(dataspace_uri: str) -> bool:
    """Whether a workspace may have a dataspace ``dataspace_uri`` that does
    not run: one whose dataspaces could not be listed, or one where that
    dataspace did not start. A callback that names no workspace must not be
    resolved then (BE-21)."""
    with _lock:
        return _ownership_unknown(str(dataspace_uri))


def _ownership_unknown(dataspace_uri: str) -> bool:
    """:func:`dataspace_ownership_unknown`; call with ``_lock`` held. A
    dataspace refused by the outbound policy does not run either, though it
    is not tried again (BE-69)."""
    return (
        bool(_unlisted_workspaces)
        or any(dataspace_uri in uris for uris in _not_started.values())
        or any(key.endswith(f"::{dataspace_uri}") for key in _refused)
    )


def legacy_callback_candidates(dataspace_uri: str) -> list | None:
    """The running connectors of every workspace with a dataspace
    ``dataspace_uri``, for a callback that names no workspace; ``None`` while
    :func:`dataspace_ownership_unknown`. Both are read in one step, so a
    start finishing meanwhile cannot make an incomplete list look complete
    (BE-21)."""
    suffix = f"::{dataspace_uri}"
    with _lock:
        if _ownership_unknown(str(dataspace_uri)):
            return None
        return [c for k, c in dataspace_connectors.items() if k.endswith(suffix)]


def forget_dataspace(workspace_uri: str, node_uri: str) -> None:
    """Forget a dataspace whose node was deleted: it no longer counts as not
    started (which would hold up callbacks that name no workspace)."""
    with _lock:
        _not_started.get(workspace_uri, set()).discard(str(node_uri))
        _incomplete.discard(_connector_key(workspace_uri, str(node_uri)))
        _refused.discard(_connector_key(workspace_uri, str(node_uri)))


def reconcile_dataspace(workspace_uri: str, node_uri: str) -> None:
    """Have the next request of the workspace start the dataspace again if
    it does not run, or start and sync it again if it does, so its EDC
    offers follow its stored node: after a change whose outcome in the
    knowledge graph or the EDC is not known (BE-20, BE-63)."""
    key = _connector_key(workspace_uri, str(node_uri))
    with _lock:
        if key in dataspace_connectors:
            _incomplete.add(key)
        _initialized_workspaces.discard(workspace_uri)
        _lazy_retry_at.pop(workspace_uri, None)


def _settled(workspace_uri: str) -> bool:
    """Whether no dataspace of the workspace waits to be started or synced
    again (a load that checked them earlier must not mark the workspace as
    loaded over a later :func:`reconcile_dataspace`); call with ``_lock``
    held."""
    prefix = f"{workspace_uri}::"
    return not _not_started.get(workspace_uri) and not any(
        key.startswith(prefix) for key in _incomplete
    )


def _record_started(
    workspace_uri: str,
    node_uri: str,
    gone: bool = False,
    kg_connector: SINDITKGConnector | None = None,
) -> None:
    """Record whether the dataspace runs (or is ``gone``, or refused by the
    outbound policy) after a start, made through ``kg_connector``."""
    key = _connector_key(workspace_uri, node_uri)
    with _lock:
        if (
            workspace_gone(kg_connector)
            if kg_connector is not None
            else workspace_closed(workspace_uri)
        ):
            return  # deleted: its delete keeps the record (B10.1)
        uris = _not_started.setdefault(workspace_uri, set())
        if gone or key in dataspace_connectors or key in _refused:
            uris.discard(node_uri)
        else:
            uris.add(node_uri)


def dataspace_lock(workspace_uri: str, node_uri: str) -> threading.RLock:
    """The lock of the dataspace ``node_uri`` in ``workspace_uri``: hold it
    to change whether that dataspace runs (and its node) in one step."""
    with _lock:
        return _dataspace_locks.setdefault(
            _connector_key(workspace_uri, str(node_uri)), threading.RLock()
        )


# --------------------------------------------------------------------- helpers

# The callback URL a withdraw-only connector is built with when its node has
# none; it never publishes, so it is never sent.
WITHDRAW_ONLY_BASE_URL = "http://withdraw-only.invalid"


def _build_connector_from_node(
    node: DataspaceManagement,
    username: str | None,
    kg_connector: SINDITKGConnector,
    *,
    withdraw_only: bool = False,
) -> DataspaceConnector | None:
    """Instantiate a :class:`DataspaceConnector` from the KG node alone.

    All connection parameters live on the ``DataspaceManagement`` node itself
    so the same SINDIT instance can talk to multiple dataspaces with
    different EDC endpoints, service users and SINDIT base URLs.

    An EDC endpoint the outbound policy refuses raises
    ``DestinationRefused``.

    Key paths are resolved in the vault of ``username`` (the node's owner)
    only, never in the global vault (BE-06). A key path that is set but not
    in that vault builds nothing (``None``), so the EDC is not contacted
    without its key; a missing ``username`` raises ``VaultOwnerRequired``.
    The connector reads and writes through ``kg_connector``, bound to the
    node's workspace.

    ``withdraw_only`` builds a connector that only withdraws offers (a
    deleted dataspace that does not run): it needs the management settings
    and key only, not the callback URL and key, and must not publish.
    """
    require_vault_owner(username)
    if node is None or not getattr(node, "endpoint", None):
        return None
    # An EDC endpoint the outbound policy refuses: ``DestinationRefused``,
    # before the vault is read (BE-69).
    check_url(str(node.endpoint))

    sindit_api_base_url = (
        str(node.sinditApiBaseUrl) if getattr(node, "sinditApiBaseUrl", None) else None
    )
    if withdraw_only:
        # Used only in the data address of a publish, which this connector
        # never makes.
        sindit_api_base_url = sindit_api_base_url or WITHDRAW_ONLY_BASE_URL
    if not sindit_api_base_url:
        logger.error(
            "Dataspace %s is missing sinditApiBaseUrl; cannot build connector",
            node_ref(node.uri),
        )
        return None

    try:
        auth_key = resolve_user_secret(
            username, getattr(node, "authenticationKeyPath", None)
        )
        callback_key = (
            None
            if withdraw_only
            else resolve_user_secret(
                username, getattr(node, "sinditCallbackKeyPath", None)
            )
        )
    except UnresolvedSecret as e:
        log_error("Dataspace %s not started", e, node_ref(node.uri))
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
    """Persist ``isActive = False`` on the dataspace node in its workspace:
    only that value, so nothing else of the node is put back (BE-23)."""
    try:
        workspace_kg.set_node_flag(
            node_uri,
            DataspaceManagement.CLASS_URI,
            DataspaceManagement.mapping["isActive"],
            False,
        )
    except Exception as e:  # noqa: BLE001
        log_error(
            "Failed to mark dataspace %s inactive",
            e,
            node_ref(node_uri),
            level=logging.WARNING,
        )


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

    Runs under the dataspace's own lock (:func:`dataspace_lock`); the vault,
    the EDC and the knowledge graph are not contacted under the registry
    lock, so one slow dataspace does not hold up the others.
    """
    require_vault_owner(username)
    if node is None:
        return None
    node_uri = str(node.uri)
    workspace_uri = kg_connector.get_graph_uri()
    node.sinditWorkspaceUri = workspace_uri
    key = _connector_key(workspace_uri, node_uri)

    with dataspace_lock(workspace_uri, node_uri):
        try:
            return _update_dataspace_locked(node, replace, username, kg_connector, key)
        finally:
            _record_started(workspace_uri, node_uri, kg_connector=kg_connector)


def _update_dataspace_locked(
    node: DataspaceManagement,
    replace: bool,
    username: str,
    kg_connector: SINDITKGConnector,
    key: str,
) -> DataspaceConnector | None:
    """:func:`update_dataspace_node`, with the dataspace's lock held."""
    node_uri = str(node.uri)
    if workspace_gone(kg_connector):
        return None  # its workspace was deleted: changes nothing (B10.1)
    with _lock:
        existing = dataspace_connectors.get(key)
    if existing is not None and not replace:
        return existing

    if existing is not None:
        try:
            existing.stop(no_update_connection_status=True)
        except Exception:  # noqa: BLE001
            pass
        with _lock:
            dataspace_connectors.pop(key, None)
            _incomplete.discard(key)
            # Not running until replaced, in the same step (BE-21).
            if not workspace_gone(kg_connector):
                _not_started.setdefault(key.split("::", 1)[0], set()).add(node_uri)

    # ``isActive`` is system-maintained (set by ``start``/``stop`` and
    # health-check), so we always build & start the connector here. The
    # actual reachability of the EDC determines the persisted status.
    with _lock:
        if key in _refused and not workspace_gone(kg_connector):
            # Not running until this attempt ends: callbacks naming no
            # workspace stay closed for its URI meanwhile (BE-21).
            _not_started.setdefault(key.split("::", 1)[0], set()).add(node_uri)
            _refused.discard(key)
    try:
        connector = _build_connector_from_node(node, username, kg_connector)
    except DestinationRefused as e:
        # Settled: not retried by the startup or the requests' loading.
        log_error("Dataspace %s not started", e, node_ref(node_uri))
        _record_refused(key, kg_connector)
        connector = None
    if connector is None:
        # Nothing runs for this dataspace now (the one it replaced was
        # stopped above without a status update): record it as inactive.
        _mark_inactive(node_uri, kg_connector)
        return None

    try:
        connector.start()
    except DestinationRefused as e:
        # Its EDC redirected to a refused destination: settled, as above.
        log_error("Dataspace %s not started", e, node_ref(node_uri))
        _record_refused(key, kg_connector)
        _mark_inactive(node_uri, kg_connector)
        return None
    except Exception as e:  # noqa: BLE001
        log_error("Failed to start dataspace connector %s", e, node_ref(node_uri))
        return None

    with _lock:
        # A workspace being deleted gets no connector (B10.1).
        closed = workspace_gone(kg_connector)
        if not closed:
            dataspace_connectors[key] = connector
    if closed:
        try:
            connector.stop(no_update_connection_status=True)
        except Exception:  # noqa: BLE001
            pass
        return None
    _initial_sync(connector, node, key)
    return connector


def _record_refused(key: str, kg_connector: SINDITKGConnector) -> None:
    """Record that the outbound policy refused dataspace ``key``, unless its
    workspace is being deleted (B10.1)."""
    with _lock:
        if not workspace_gone(kg_connector):
            _refused.add(key)


def _initial_sync(connector: DataspaceConnector, node, key: str) -> bool:
    """Sync a connector just started; record it in ``_incomplete`` if its
    EDC was not reached or the sync failed. True if both worked."""
    try:
        connector.sync(node)
        synced = bool(getattr(connector, "last_sync_complete", True))
    except Exception as e:  # noqa: BLE001
        log_error("Initial sync of dataspace %s failed", e, node_ref(connector.uri))
        synced = False
    complete = synced and bool(connector.is_connected)
    with _lock:
        if complete:
            _incomplete.discard(key)
        else:
            _incomplete.add(key)
    return complete


def remove_dataspace_node(node_uri: str, workspace_uri: str | None = None) -> bool:
    """Stop the connector for ``node_uri`` and forget it.

    ``workspace_uri`` is required to build the composite registry key.  If
    omitted, falls back to a linear scan (supports callers that only have the
    node URI).
    """
    with _lock:
        if workspace_uri is not None:
            key = _connector_key(workspace_uri, str(node_uri))
        else:
            # Fallback: scan for any connector whose node URI matches.
            key = next(
                (k for k, c in dataspace_connectors.items() if c.uri == str(node_uri)),
                None,
            )
        connector = dataspace_connectors.pop(key, None) if key else None
        if connector is not None:
            # Not running now, in the same step (a callback that names no
            # workspace must not see it gone); :func:`forget_dataspace` once
            # its node is deleted (BE-21).
            _incomplete.discard(key)
            _not_started.setdefault(key.split("::", 1)[0], set()).add(str(node_uri))
    if connector is None:
        return False
    try:
        connector.stop()
    except Exception as e:  # noqa: BLE001
        log_error(
            "Error stopping dataspace connector %s",
            e,
            node_ref(node_uri),
            level=logging.WARNING,
        )
    return True


def take_down_dataspace(
    node: DataspaceManagement,
    username: str | None,
    *,
    kg_connector: SINDITKGConnector,
) -> list[str]:
    """Stop the dataspace ``node`` of ``kg_connector``'s workspace and
    withdraw its EDC offers of the nodes it lists, before its node is
    deleted (BE-20). Call with the dataspace's lock held.

    Only a registered connector is stopped; the workspace's other dataspaces
    are neither loaded nor synced. If none runs (never started, or not yet
    after a restart), the offers are withdrawn through a connector built from
    the node's management settings and its owner's vault for this only
    (the callback key is not needed): not started, not synced, not
    registered. Only this dataspace node's offers in this workspace are
    withdrawn, and contract agreements are kept
    (:meth:`DataspaceConnector.withdraw_offers`). Returns the listed URIs
    whose offers may still be in the EDC; the delete goes on regardless.
    """
    require_vault_owner(username)
    workspace_uri = kg_connector.get_graph_uri()
    node_uri = str(node.uri)
    with _lock:
        connector = dataspace_connectors.get(_connector_key(workspace_uri, node_uri))
    if connector is not None:
        remove_dataspace_node(node_uri, workspace_uri=workspace_uri)
    listed = _extract_node_uris(getattr(node, "dataspaceAssets", None))
    if not listed:
        return []
    if connector is None:
        try:
            connector = _build_connector_from_node(
                node, username, kg_connector, withdraw_only=True
            )
        except Exception as e:  # noqa: BLE001
            log_error(
                "Dataspace %s: no connector to withdraw offers", e, node_ref(node_uri)
            )
    if connector is None:
        logger.warning(
            "Dataspace %s deleted without withdrawing its EDC offers of %s",
            node_ref(node_uri),
            ", ".join(node_ref(uri) for uri in listed),
        )
        return listed
    return connector.withdraw_offers(listed)


def take_down_workspace_dataspaces(
    username: str | None, *, kg_connector: SINDITKGConnector
) -> list[str]:
    """Take down every dataspace of ``kg_connector``'s workspace before the
    workspace is deleted (B10.1), each as ``DELETE /dataspace/management``
    does (:func:`take_down_dataspace`, under its lock: connector stopped,
    offers withdrawn, agreements kept), without loading or syncing them: the
    dataspaces stored in the workspace and those running for it. Returns
    their URIs. They count as not started until the caller has deleted the
    workspace (:func:`forget_workspace_dataspaces`) or, if that failed,
    reconciled them (:func:`reconcile_dataspace`), so callbacks that name no
    workspace stay closed for their URIs meanwhile. Call after
    ``close_workspace``. A failed read of the stored dataspaces raises (as
    GraphDB raised it) before anything is taken down; an offer that could not
    be withdrawn is logged, and the delete goes on."""
    require_vault_owner(username)
    workspace_uri = kg_connector.get_graph_uri()
    stored: list[str] = []
    while True:
        page = kg_connector.get_dataspace_node_uris(
            after=stored[-1] if stored else "", limit=DATASPACE_PAGE_SIZE
        )
        stored.extend(str(uri) for uri in page)
        if len(page) < DATASPACE_PAGE_SIZE:
            break
    with _lock:
        # Its own registry key, as ``dataspaces_listing_nodes`` selects them:
        # never another workspace's whose graph URI starts with this one's.
        running = [
            c.uri
            for key, c in dataspace_connectors.items()
            if key == _connector_key(workspace_uri, c.uri)
        ]
    uris = list(dict.fromkeys(stored + running))
    for node_uri in uris:
        with dataspace_lock(workspace_uri, node_uri):
            with _lock:
                _not_started.setdefault(workspace_uri, set()).add(node_uri)
            try:
                node = kg_connector.get_dataspace_node_by_uri(node_uri)
            except NodeNotFound:
                node = None
            if isinstance(node, DataspaceManagement):
                left = take_down_dataspace(node, username, kg_connector=kg_connector)
                if left:
                    logger.warning(
                        "Dataspace %s: %d offer(s) may still be in its EDC after "
                        "its workspace was deleted",
                        node_ref(node_uri),
                        len(left),
                    )
            else:
                remove_dataspace_node(node_uri, workspace_uri=workspace_uri)
    return uris


def forget_workspace_dataspaces(workspace_uri: str, node_uris: list[str]) -> None:
    """Forget the dataspaces of a deleted workspace (taken down by
    :func:`take_down_workspace_dataspaces`) and what is known about the
    workspace's loading: they no longer hold up callbacks that name no
    workspace (B10.1)."""
    for node_uri in node_uris:
        forget_dataspace(workspace_uri, node_uri)
    with _lock:
        _initialized_workspaces.discard(workspace_uri)
        _not_started.pop(workspace_uri, None)
        _lazy_retry_at.pop(workspace_uri, None)
        _unlisted_workspaces.discard(workspace_uri)


# --------------------------------------------------------------------- init


def load_dataspaces_for_current_graph(
    force: bool = False,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
) -> None:
    """Start the ``DataspaceManagement`` nodes of a workspace that do not run
    (the fallback to loading them at startup, BE-21).

    ``kg_connector`` is bound to that workspace's graph, required (requests
    pass theirs, BE-01); the nodes are read from it.

    Skips the KG round-trip once all of this workspace's dataspaces run,
    unless ``force=True`` (``/ws/switch``), which restarts them all. A
    workspace whose nodes could not be read is tried again by the next call;
    one with a dataspace that did not start (or whose EDC was not reached)
    after ``LAZY_RETRY_INTERVAL``, starting only those (BE-21).

    Safe to call on every authenticated request — the ``_initialized_workspaces``
    guard makes subsequent calls for the same workspace a cheap set-lookup.

    ``username`` is the workspace's owner, whose vault holds the nodes' key
    paths; it is required (``VaultOwnerRequired`` otherwise).
    """
    require_vault_owner(username)
    current_graph = kg_connector.get_graph_uri()
    if workspace_gone(kg_connector):
        return  # its workspace was deleted (B10.1)
    with _lock:
        if not force and (
            current_graph in _initialized_workspaces
            or time.monotonic() < _lazy_retry_at.get(current_graph, 0.0)
        ):
            return
    not_running = _start_dataspaces(kg_connector, username, replace=force)
    if not_running is None:
        # Not read: whatever was loaded before may be out of date; the next
        # request tries again (BE-21).
        with _lock:
            if not workspace_gone(kg_connector):
                _initialized_workspaces.discard(current_graph)
                _lazy_retry_at.pop(current_graph, None)
        return
    with _lock:
        if workspace_gone(kg_connector):
            # Deleted meanwhile: its outcome says nothing about a workspace
            # created since with the same graph (B10.1).
            return
        if not_running:
            _lazy_retry_at[current_graph] = time.monotonic() + LAZY_RETRY_INTERVAL
            _initialized_workspaces.discard(current_graph)
        else:
            _lazy_retry_at.pop(current_graph, None)
            if _settled(current_graph):
                _initialized_workspaces.add(current_graph)


def start_missing_dataspaces(
    username: str,
    kg_connector: SINDITKGConnector,
    stop: threading.Event | None = None,
) -> bool:
    """Start every dataspace of ``kg_connector``'s workspace that does not
    run, leaving running ones as they are (startup, BE-21); one whose EDC was
    not reached, or whose initial sync failed, is started and synced again.

    True when every dataspace of the workspace runs; False when its nodes
    could not be read, one of them did not start, or ``stop`` was set before
    all were tried, so that the caller can try again later.
    """
    require_vault_owner(username)
    current_graph = kg_connector.get_graph_uri()
    if workspace_gone(kg_connector):
        return True  # its workspace was deleted: nothing to start (B10.1)
    not_running = _start_dataspaces(kg_connector, username, replace=False, stop=stop)
    if not_running is None:
        return False
    if not not_running:
        with _lock:
            if workspace_gone(kg_connector):
                return True  # deleted meanwhile: records nothing (B10.1)
            _lazy_retry_at.pop(current_graph, None)
            if _settled(current_graph):
                _initialized_workspaces.add(current_graph)
    return not not_running


# Waits (seconds) before each further startup attempt for a workspace whose
# dataspaces did not all start (GraphDB, the vault, a key or an EDC not there
# yet); then it is left to the requests' loading.
STARTUP_RETRY_DELAYS: tuple[float, ...] = (10, 30, 60, 120, 300, 600)

# Workspaces loaded at the same time at startup.
STARTUP_WORKERS = 4


def start_all_dataspaces(
    workspaces: list[tuple[str, SINDITKGConnector]],
    *,
    stop: threading.Event,
    first_attempts: dict[str, threading.Event] | None = None,
) -> None:
    """Start the dataspaces of ``workspaces`` (owner, bound connector) at
    startup, ``STARTUP_WORKERS`` workspaces at a time; a workspace whose
    dataspaces did not all start is tried again after each of
    ``STARTUP_RETRY_DELAYS``, without holding a worker while it waits. The
    event of a workspace in ``first_attempts`` (by graph URI) is set when its
    first attempt ends. Stops when ``stop`` is set; never raises (BE-21)."""
    first_attempts = first_attempts or {}
    attempts = [0] * len(workspaces)
    due = {i: 0.0 for i in range(len(workspaces))}
    running: dict = {}

    def attempt(i: int) -> bool:
        username, kg = workspaces[i]
        try:
            return start_missing_dataspaces(username, kg, stop=stop)
        except Exception as e:  # noqa: BLE001
            log_error("Starting a workspace's dataspaces failed", e)
            return False

    pool = ThreadPoolExecutor(STARTUP_WORKERS, thread_name_prefix="dataspace-start")
    try:
        while (due or running) and not stop.is_set():
            now = time.monotonic()
            for i in [i for i, at in due.items() if at <= now]:
                del due[i]
                running[pool.submit(attempt, i)] = i
            timeout = max(0.0, min(due.values()) - now) if due else None
            if not running:
                stop.wait(timeout)
                continue
            done, _ = wait(running, timeout=timeout, return_when=FIRST_COMPLETED)
            for future in done:
                i = running.pop(future)
                started = future.result()
                attempts[i] += 1
                graph = workspaces[i][1].get_graph_uri()
                if graph in first_attempts:
                    first_attempts[graph].set()
                if started:
                    continue
                if attempts[i] <= len(STARTUP_RETRY_DELAYS):
                    due[i] = time.monotonic() + STARTUP_RETRY_DELAYS[attempts[i] - 1]
                else:
                    logger.warning(
                        "Gave up starting a workspace's dataspaces at startup "
                        "after %d attempts; its owner's dataspace requests try "
                        "again",
                        attempts[i],
                    )
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        for event in first_attempts.values():
            event.set()


def _list_dataspace_uris(
    kg_connector: SINDITKGConnector, stop: threading.Event | None = None
) -> list[str] | None:
    """URIs of all dataspace nodes of the workspace, read page by page (the
    URIs only, each page after the last URI read, so a node deleted meanwhile
    does not hide a later one; each node is read when it is started); ``None``
    if the knowledge graph could not be read or ``stop`` was set."""
    uris: list[str] = []
    try:
        while True:
            if stop is not None and stop.is_set():
                return None
            page = kg_connector.get_dataspace_node_uris(
                after=uris[-1] if uris else "", limit=DATASPACE_PAGE_SIZE
            )
            uris.extend(str(uri) for uri in page)
            if len(page) < DATASPACE_PAGE_SIZE:
                return uris
    except Exception as e:  # noqa: BLE001
        log_error("Failed to load dataspace nodes for current graph", e)
        return None


def _start_dataspaces(
    kg_connector: SINDITKGConnector,
    username: str,
    *,
    replace: bool,
    stop: threading.Event | None = None,
) -> list[str] | None:
    """Start the dataspaces stored in ``kg_connector``'s workspace (all of
    them with ``replace``, else those not running). Returns the URIs of those
    that do not run, or ``None`` if the nodes could not be read."""
    current_graph = kg_connector.get_graph_uri()
    if workspace_gone(kg_connector):
        return []  # deleted: nothing to start or record (B10.1)
    uris = _list_dataspace_uris(kg_connector, stop)
    with _lock:
        if workspace_gone(kg_connector):
            return []
        if uris is None:
            _unlisted_workspaces.add(current_graph)
        else:
            # Listed but not running yet counts as not started until each is
            # started, before the workspace stops counting as unlisted.
            pending = _not_started.setdefault(current_graph, set())
            for node_uri in uris:
                if _connector_key(current_graph, node_uri) not in dataspace_connectors:
                    pending.add(node_uri)
            _unlisted_workspaces.discard(current_graph)
            # Waiting ones that are not listed (a delete whose outcome was not
            # known): checked too, so one found gone stops waiting.
            prefix = f"{current_graph}::"
            waiting = set(pending) | {
                key[len(prefix) :] for key in _incomplete if key.startswith(prefix)
            }
            uris = uris + sorted(waiting - set(uris))
    if uris is None:
        return None
    not_running = []
    for n, node_uri in enumerate(uris):
        if stop is not None and stop.is_set():
            return not_running + uris[n:]
        try:
            started = _start_dataspace(kg_connector, username, node_uri, replace)
        except Exception as e:  # noqa: BLE001
            log_error("Failed to (re)start dataspace %s", e, node_ref(node_uri))
            started = False
        if not started:
            not_running.append(node_uri)
    return not_running


def _start_dataspace(
    kg_connector: SINDITKGConnector, username: str, node_uri: str, replace: bool
) -> bool:
    """Start one dataspace from its node as stored now, under its lock: a
    dataspace deleted since it was listed is not started. True if it runs
    (or is gone, or its EDC endpoint is refused: BE-69)."""
    current_graph = kg_connector.get_graph_uri()
    with dataspace_lock(current_graph, node_uri):
        started = False
        try:
            started = _start_dataspace_locked(kg_connector, username, node_uri, replace)
            return started
        finally:
            # Recorded before the lock is released, so a delete that follows
            # is not undone (started, or found gone: not pending).
            _record_started(
                current_graph, node_uri, gone=started, kg_connector=kg_connector
            )


def _start_dataspace_locked(
    kg_connector: SINDITKGConnector, username: str, node_uri: str, replace: bool
) -> bool:
    """:func:`_start_dataspace`, with the dataspace's lock held."""
    current_graph = kg_connector.get_graph_uri()
    if workspace_gone(kg_connector):
        return True  # its workspace was deleted: nothing to start (B10.1)
    key = _connector_key(current_graph, node_uri)
    try:
        node = kg_connector.get_dataspace_node_by_uri(node_uri)
    except NodeNotFound:
        node = None
    if not isinstance(node, DataspaceManagement):
        with _lock:
            _incomplete.discard(key)
        return True
    # The workspace is the graph the node is stored in, whatever the node
    # says: nodes saved before BE-04 may name another user's workspace.
    node.sinditWorkspaceUri = current_graph
    with _lock:
        existing = dataspace_connectors.get(key)
        incomplete = key in _incomplete
        refused = key in _refused
    if refused and not replace:
        return True  # settled until it is saved again (BE-69)
    if existing is None or replace:
        connector = update_dataspace_node(
            node, replace=replace, username=username, kg_connector=kg_connector
        )
        with _lock:
            return (connector is not None and key not in _incomplete) or (
                key in _refused
            )
    if not incomplete:
        return True
    # Running, but its EDC was not reached or its sync failed: again.
    existing.start()
    return _initial_sync(existing, node, key)


# ----------------------------------------------------------------- KG hook API


def dataspaces_listing_nodes(
    node_uris, *, kg_connector: SINDITKGConnector
) -> dict[str, list[str]]:
    """For each of ``node_uris``, the URIs of the running dataspaces of
    ``kg_connector``'s workspace whose published list (``dataspaceAssets``)
    contains it. Each dataspace is read once.

    Read before the nodes are deleted: deleting one also removes it from
    those lists. Only running dataspaces are read (none, usually, so nothing
    is read); one that is no longer stored is left out. Any other read
    failure raises, so the caller can leave the nodes in place and the lists
    intact.
    """
    listing = {str(uri): [] for uri in node_uris}
    if not listing:
        return listing  # nothing to read for (a connection, a deployment)
    workspace_uri = kg_connector.get_graph_uri()
    with _lock:
        running = [
            c.uri
            for key, c in dataspace_connectors.items()
            if key == _connector_key(workspace_uri, c.uri)
        ]
    for dataspace_uri in running:
        try:
            node = kg_connector.get_dataspace_node_by_uri(dataspace_uri)
        except NodeNotFound:
            continue
        if not isinstance(node, DataspaceManagement):
            continue
        assets = getattr(node, "dataspaceAssets", None) or []
        for uri in {str(getattr(a, "uri", a)) for a in assets} & listing.keys():
            listing[uri].append(dataspace_uri)
    return listing


def unpublish_node_from_dataspaces(
    node_uri: str, dataspace_uris: list[str], *, workspace_uri: str
) -> None:
    """Best-effort unpublish of ``node_uri`` through the running connectors of
    ``dataspace_uris`` in ``workspace_uri`` only (BE-14), as listed by
    :func:`dataspaces_listing_nodes` before the node was deleted."""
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
            log_error(
                "Failed to unpublish node %s from dataspace %s",
                e,
                node_ref(node_uri),
                node_ref(dataspace_uri),
            )
