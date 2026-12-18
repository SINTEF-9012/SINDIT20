"""Lifecycle management for AI inference invokers.

Mirrors the shape of ``connectors/setup_connectors.py`` without using the
connector factory (AI inference has no type-dispatcher; each deployment
node directly carries its endpoint config).

Runtime state
-------------
``ai_model_invokers``
    ``{ (workspace graph, deployment_uri): AIModelInvoker }`` — one invoker
    per ``AIModelDeployment`` node that has a non-null ``endpointUrl``.
``ai_inference_properties``
    ``{ (workspace graph, property_uri): AIInferencePropertyInvoker }`` — one
    invoker per ``AIInferenceProperty`` node.

Startup ordering
----------------
Deployments are initialised first so their invokers exist before
inference-property invokers try to attach to them — the same ordering
that ``initialize_connections_and_properties`` uses for connections and
properties.
"""

from __future__ import annotations

import logging
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor

from sindit.ai_inference.ai_inference_property_invoker import (
    AIInferencePropertyInvoker,
    InferenceFailed,
    update_interval_of,
)
from sindit.ai_inference.ai_model_invoker import AIModelInvoker
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.initialize_vault import (
    UnresolvedSecret,
    require_vault_owner,
    resolve_user_secret,
)
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.knowledge_graph.ai_inference_model import AIInferenceProperty
from sindit.knowledge_graph.kg_connector import NodeNotFound, SINDITKGConnector
from sindit.util.runtime_registry import (
    KeyLocks,
    Tickets,
    registry_key,
    workspace_gone,
)
from sindit.util.log import log_error, logger, node_ref
from sindit.util.outbound import DestinationRefused

# ---------------------------------------------------------------------------
# Runtime registries
# ---------------------------------------------------------------------------

# Keyed by (workspace graph URI, node URI) (``registry_key``, BE-12): the same
# URI in two workspaces has two independent invokers.
ai_model_invokers: dict[tuple[str, str], AIModelInvoker] = {}
ai_inference_properties: dict[tuple[str, str], AIInferencePropertyInvoker] = {}
# Property invokers waiting for their deployment's invoker (stopped because
# its endpoint was cleared or its replacement could not be built, or not
# built yet): (workspace, property URI) -> deployment URI. They are attached
# when that deployment's invoker is built in that workspace.
_orphaned_properties: dict[tuple[str, str], str] = {}
# Deployments whose last build was refused by the outbound policy (BE-69):
# an on-demand call names that reason (422). Cleared by every teardown.
_refused_deployments: set[tuple[str, str]] = set()

_pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="ai_inf_init")
# The requests that change a deployment's invoker (saves, refreshes,
# deletions), in the order they were made: only the newest may change it
# (BE-42). Its key lock runs them one at a time per deployment.
_tickets = Tickets()
# One update of an inference property at a time (B6.9).
_property_locks = KeyLocks()
# One store lock per inference property (workspace, URI), shared by its
# successive invokers (held while one stores a result): a new invoker stores
# no result before the one its predecessor is storing, so an older result
# never overwrites a newer one (B6.9). Kept while an invoker uses it.
_store_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
# Held only while the registries are read or changed, so that a check and the
# replacement that depends on it are one step. Nothing that waits (a GraphDB
# or vault call, a model call or a result being stored, an invoker stopping)
# runs under it: one slow endpoint or workspace holds up no other (B6.9).
_registry_lock = threading.RLock()


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _iter_nodes_by_class(class_uri: str, batch_size: int, kg: SINDITKGConnector):
    """Yield all KG nodes of a given class from ``kg`` (the caller's
    workspace), handling pagination."""
    skip = 0
    seen: set[str] = set()
    while True:
        batch = kg.load_nodes_by_class(class_uri, skip=skip, limit=batch_size)
        if not batch:
            break
        for node in batch:
            node_uri = str(getattr(node, "uri", ""))
            if node_uri and node_uri not in seen:
                seen.add(node_uri)
                yield node
        if len(batch) < batch_size:
            break
        skip += len(batch)


def _deployment_uri_from_ref(ref) -> str | None:
    """Extract the URI string from an inferenceDeployment field value."""
    if ref is None:
        return None
    if isinstance(ref, URIRefNode):
        return str(ref.uri)
    if isinstance(ref, AIModelDeployment):
        return str(ref.uri)
    if hasattr(ref, "uri"):
        return str(ref.uri)
    return str(ref)


def _load_optional(kg: SINDITKGConnector, uri: str):
    """Node ``uri`` of ``kg``'s workspace, or None if it is not stored
    (``NodeNotFound``); other errors, such as a stored node of an unknown
    class, reach the caller."""
    try:
        return kg.load_node_by_uri(uri)
    except NodeNotFound:
        return None


def _store_lock_of(key: tuple[str, str]):
    """The store lock of inference property ``key`` (registry lock held)."""
    lock = _store_locks.get(key)
    if lock is None:
        lock = _store_locks[key] = threading.Lock()
    return lock


def _retire(runtime) -> None:
    """Retire an invoker (deployment or property) that is no longer
    registered: it writes nothing from now on, and a write in progress has
    ended when this returns (it waits for it: never under the registry
    lock)."""
    retire = getattr(runtime, "retire", None)
    if retire is not None:
        retire()
    else:
        runtime.retired = True


def _stop_quietly(invoker) -> None:
    try:
        invoker.stop(no_update_connection_status=True)
    except Exception as exc:
        log_error(
            "Could not stop AI invoker %s",
            exc,
            node_ref(invoker.uri),
            level=logging.DEBUG,
        )


def _take_out(prop_invoker, detach: bool = False):
    """Take ``prop_invoker`` out of service (registry lock held, nothing
    waited for): it starts no model call or write from now on. With
    ``detach`` it leaves its deployment invoker now, so a new invoker of the
    same URI can take its place there. Returns what ``_release`` does after
    the lock is released: wait for a result it is storing, then detach it
    (B6.9)."""
    prop_invoker.retired = True
    connector = prop_invoker.connector
    if detach and connector is not None:
        connector.detach(prop_invoker)

    def release():
        # Waits for a result it is storing.
        _retire(prop_invoker)
        prop_invoker.connector = None
        if connector is not None:
            connector.detach(prop_invoker)

    return release


def _release(taken_out: list) -> None:
    """Finish what ``_take_out`` and ``_tear_down_deployment`` took out of
    the registries; registry lock not held."""
    for release in taken_out:
        try:
            release()
        except Exception as exc:
            log_error("Could not release an AI invoker", exc, level=logging.DEBUG)


def _set_inactive(uri: str, kg: SINDITKGConnector) -> None:
    """Store ``isActive = False`` on deployment ``uri`` in its workspace:
    only that value, and nothing if the deployment is not stored (deleted).
    A failure is logged."""
    try:
        kg.set_node_flag(
            uri,
            AIModelDeployment.CLASS_URI,
            AIModelDeployment.mapping["isActive"],
            False,
        )
    except Exception as exc:
        log_error(
            "AI deployment %s: could not store isActive=False", exc, node_ref(uri)
        )


def _tear_down_deployment(key: tuple[str, str], keep_properties: bool) -> list:
    """Take the invoker of deployment ``key`` out of the registry (registry
    lock held, nothing waited for). With ``keep_properties`` its property
    invokers wait as orphans, attached again (as new invokers) when the
    deployment's invoker is built in that workspace (decision 21, B2.2;
    BE-39); otherwise they are forgotten. Returns what ``_release`` does
    after the lock is released: wait for a result being stored, stop the
    invoker (B6.9)."""
    _refused_deployments.discard(key)
    old = ai_model_invokers.pop(key, None)
    if old is None:
        return []
    old.retired = True
    taken_out = []
    for prop_invoker in list(old._observers.values()):
        prop_key = (key[0], str(prop_invoker.uri))
        taken_out.append(_take_out(prop_invoker))
        if ai_inference_properties.get(prop_key) is prop_invoker:
            del ai_inference_properties[prop_key]
            if keep_properties:
                _orphaned_properties[prop_key] = key[1]

    def stop():
        _retire(old)
        _stop_quietly(old)
        logger.info("AI invoker %s stopped", node_ref(key[1]))

    return [stop] + taken_out


# ---------------------------------------------------------------------------
# Deployment invoker lifecycle
# ---------------------------------------------------------------------------


def update_deployment_invoker(
    node: AIModelDeployment,
    replace: bool = True,
    async_start: bool = False,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
    reload: bool = False,
) -> AIModelInvoker | None:
    """Create or refresh an ``AIModelInvoker`` for the given deployment node.

    Without ``node.endpointUrl`` it builds nothing, and the invoker this
    workspace had for the node stops (BE-39); safe to call after saving any
    ``AIModelDeployment``. With ``replace`` false it only makes sure an
    invoker runs, and does nothing while another request for the deployment
    is in progress. A later request (a save, a refresh or a deletion) always
    wins over one still queued (BE-42). With ``reload`` the node is read
    again when the request runs (refreshes, and saves: a save made later
    wins whatever order the saves reach here, B6.9).

    ``username`` is the node's owner, whose vault holds ``apiKeyPath``; it is
    required (``VaultOwnerRequired`` otherwise). ``kg_connector`` is bound to
    the node's workspace; a new invoker reads and writes through it.
    """
    require_vault_owner(username)
    key = registry_key(kg_connector, node.uri)
    ticket = _tickets.take(key, supersede=replace)
    if ticket is None:
        with _registry_lock:
            return None if async_start else ai_model_invokers.get(key)

    def _update():
        try:
            # One request of a deployment at a time: an older one finishes
            # (or, superseded, gives way) before a newer one runs.
            with _tickets.lock(key):
                return _update_deployment(
                    key, ticket, node, replace, username, kg_connector, reload
                )
        finally:
            _tickets.release(key, ticket)

    if not async_start:
        return _update()

    def _update_logged():
        try:
            _update()
        except Exception as exc:
            log_error(
                "update_deployment_invoker (async): failed for %s",
                exc,
                node_ref(key[1]),
            )

    _pool.submit(_update_logged)
    return None


def _replace_deployment(key, invoker, refused: bool = False, kg=None) -> bool:
    """Install ``invoker`` (None: none) as deployment ``key``'s, attach the
    property invokers waiting for it, and stop the one it replaces. The
    registry lock is held only for the swap; the old invoker is stopped
    after it, and before the new one starts (B6.9). False if ``invoker`` was
    not installed: the workspace of ``kg`` (the request's) is being deleted
    (B10.1)."""
    with _registry_lock:
        taken_out = _tear_down_deployment(key, keep_properties=True)
        if invoker is not None and kg is not None and workspace_gone(kg):
            invoker = None  # not started: nothing to stop
            installed = False
        else:
            installed = True
        if refused:
            _refused_deployments.add(key)
        if invoker is not None:
            ai_model_invokers[key] = invoker
            for prop_key, deployment_uri in list(_orphaned_properties.items()):
                if prop_key[0] == key[0] and deployment_uri == key[1]:
                    del _orphaned_properties[prop_key]
                    if prop_key not in ai_inference_properties:
                        prop_invoker = AIInferencePropertyInvoker(
                            uri=prop_key[1],
                            kg_connector=invoker.kg_connector,
                            store_lock=_store_lock_of(prop_key),
                        )
                        invoker.attach(prop_invoker)
                        ai_inference_properties[prop_key] = prop_invoker
    # A late answer of the old endpoint is not stored once this returns.
    _release(taken_out)
    return installed


def _update_deployment(
    key: tuple[str, str],
    ticket: int,
    node: AIModelDeployment,
    replace: bool,
    username: str | None,
    kg: SINDITKGConnector,
    reload: bool,
) -> AIModelInvoker | None:
    """The request holding ``ticket`` (and ``key``'s lock): reads, the vault
    and the start run without the registry lock."""
    node_uri = key[1]
    if not _tickets.is_current(key, ticket):
        return None  # a newer request decides
    if workspace_gone(kg):
        return None  # its workspace was deleted: changes nothing (B10.1)
    if reload:
        node = _load_optional(kg, node_uri)
        if not _tickets.is_current(key, ticket):
            return None  # saved again while it was read: that request decides
        if not isinstance(node, AIModelDeployment):
            with _registry_lock:
                taken_out = _tear_down_deployment(key, keep_properties=False)
            _release(taken_out)
            return None

    if not node.endpointUrl:
        _replace_deployment(key, None)
        _set_inactive(node_uri, kg)
        return None

    with _registry_lock:
        existing = ai_model_invokers.get(key)
    if existing is not None and not replace:
        return existing

    # Resolve the API key in the owner's vault only, never the global one
    # (BE-06); secret never stored/logged. A path that is set but not in that
    # vault creates no invoker, so the endpoint is not called without its key,
    # and the invoker this workspace had for the node stops (B2.2).
    try:
        api_key = resolve_user_secret(username, node.apiKeyPath)
    except UnresolvedSecret as exc:
        log_error(
            "update_deployment_invoker: no invoker for %s",
            exc,
            node_ref(node_uri),
            level=logging.WARNING,
        )
        _replace_deployment(key, None)
        _set_inactive(node_uri, kg)
        return None

    # Each attached property is polled at its own updateInterval (BE-41);
    # a deployment has none.
    invoker = AIModelInvoker(
        deployment_node=node,
        api_key=api_key,
        uri=node_uri,
        kg_connector=kg,
    )
    # An endpoint the outbound policy refuses gets no invoker either, as a
    # missing key (BE-69).
    try:
        invoker.check_destination()
    except DestinationRefused as exc:
        log_error(
            "update_deployment_invoker: no invoker for %s",
            exc,
            node_ref(node_uri),
            level=logging.WARNING,
        )
        _replace_deployment(key, None, refused=True)
        _set_inactive(node_uri, kg)
        return None

    # The old invoker stops; its property invokers are rebuilt for the new
    # one (a late answer of the old endpoint is not stored).
    if not _replace_deployment(key, invoker, kg=kg):
        return None  # never started: its workspace is being deleted
    try:
        invoker.start()
    except Exception as exc:
        log_error(
            "update_deployment_invoker: failed to start invoker for %s",
            exc,
            node_ref(node_uri),
        )
        _set_inactive(node_uri, kg)

    return invoker


def remove_deployment_invoker(
    node_uri: str, *, kg_connector: SINDITKGConnector
) -> bool:
    """Stop and remove the ``AIModelInvoker`` of the given deployment in the
    workspace ``kg_connector`` is bound to, with its property invokers; a
    start still queued for it does nothing."""
    key = registry_key(kg_connector, node_uri)
    ticket = _tickets.take(key)
    try:
        with _tickets.lock(key):
            with _registry_lock:
                for prop_key, deployment_uri in list(_orphaned_properties.items()):
                    if prop_key[0] == key[0] and deployment_uri == key[1]:
                        del _orphaned_properties[prop_key]
                removed = key in ai_model_invokers
                taken_out = _tear_down_deployment(key, keep_properties=False)
            _release(taken_out)
    finally:
        _tickets.release(key, ticket)
    return removed


def stop_workspace_invokers(graph_uri: str) -> None:
    """Stop and forget every AI invoker of workspace ``graph_uri`` (its
    delete, B10.1), as ``remove_deployment_invoker`` does for one deployment:
    each deployment under a ticket and its lock, so a request still queued
    for it does nothing and one running has ended first; property invokers
    with their deployment, any other one (and waiting ones) after. Call after
    ``close_workspace``: then nothing of the workspace is installed again.
    No status is written."""
    with _registry_lock:
        deployment_keys = [key for key in ai_model_invokers if key[0] == graph_uri]
    for key in deployment_keys:
        ticket = _tickets.take(key)
        try:
            with _tickets.lock(key):
                with _registry_lock:
                    taken_out = _tear_down_deployment(key, keep_properties=False)
                _release(taken_out)
        finally:
            _tickets.release(key, ticket)
    with _registry_lock:
        taken_out = []
        for key in [key for key in ai_inference_properties if key[0] == graph_uri]:
            taken_out.append(_take_out(ai_inference_properties.pop(key)))
        for key in [key for key in _orphaned_properties if key[0] == graph_uri]:
            del _orphaned_properties[key]
        for key in [key for key in _refused_deployments if key[0] == graph_uri]:
            _refused_deployments.discard(key)
    _release(taken_out)


# ---------------------------------------------------------------------------
# Inference property lifecycle
# ---------------------------------------------------------------------------


def update_inference_property_node(
    node: AIInferenceProperty,
    replace: bool = True,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
    reload: bool = False,
) -> AIInferencePropertyInvoker | None:
    """Create or refresh an ``AIInferencePropertyInvoker`` for the given node.

    ``username`` is the node's owner; it is required (``VaultOwnerRequired``
    otherwise), since the deployment it uses may be built here.
    ``kg_connector`` is bound to the node's workspace: the deployment is read
    from it and a new invoker reads and writes through it. The invoker this
    workspace had for the node is detached first, also when no new one can
    be built (BE-39); a property whose deployment has no invoker waits for
    it. With ``reload`` the node is read again when the update runs
    (refreshes, and saves: of two saves, the later settings run, B6.9), so a
    node read before an update cannot undo it; one no longer stored loses
    its invoker. Updates of one property run one at a time; the registry
    lock is held only while the registries change (B6.9).
    """
    require_vault_owner(username)
    key = registry_key(kg_connector, node.uri)
    taken_out = []
    try:
        with _property_locks.hold(key):
            return _update_inference_property(
                key, node, replace, username, kg_connector, taken_out, reload
            )
    finally:
        # The old invoker's result being stored is waited for here, not
        # under a lock other updates need (B6.9).
        _release(taken_out)


def _update_inference_property(
    key: tuple[str, str],
    node: AIInferenceProperty,
    replace: bool,
    username: str | None,
    kg: SINDITKGConnector,
    taken_out: list,
    reload: bool,
) -> AIInferencePropertyInvoker | None:
    node_uri = key[1]
    if workspace_gone(kg):
        return None  # its workspace was deleted: changes nothing (B10.1)
    if reload:
        node = _load_optional(kg, node_uri)
        if not isinstance(node, AIInferenceProperty):
            with _registry_lock:
                _orphaned_properties.pop(key, None)
                gone = ai_inference_properties.pop(key, None)
                if gone is not None:
                    taken_out.append(_take_out(gone))
            return None

    with _registry_lock:
        existing = ai_inference_properties.get(key)
        if existing is not None and not replace and existing.connector is not None:
            return existing

    deployment_uri = _deployment_uri_from_ref(node.inferenceDeployment)
    with _registry_lock:
        # The invoker this workspace had for the node stops now, also when
        # no new one can be built or what follows fails (BE-39).
        _orphaned_properties.pop(key, None)
        existing = ai_inference_properties.pop(key, None)
        if existing is not None:
            # Detached now, so the new invoker can take its place on the
            # same deployment below.
            taken_out.append(_take_out(existing, detach=True))
        if not deployment_uri:
            logger.debug(
                "update_inference_property_node: %s has no inferenceDeployment, "
                "skipping",
                node_ref(node_uri),
            )
            return None
        deployment_key = registry_key(kg, deployment_uri)
        # Waits for the deployment it names now (attached when that
        # deployment's invoker is built in this workspace), until attached
        # below.
        _orphaned_properties[key] = deployment_uri
        missing = deployment_key not in ai_model_invokers
    if missing:
        # Ensure a deployment invoker exists (of this workspace): built from
        # the deployment as stored when its request runs (B6.9).
        update_deployment_invoker(
            AIModelDeployment(uri=deployment_uri),
            replace=False,
            username=username,
            kg_connector=kg,
            reload=True,
        )

    with _registry_lock:
        invoker = ai_model_invokers.get(deployment_key)
        current = ai_inference_properties.get(key)
        if current is not None:
            if invoker is not None and current.connector is invoker:
                # Attached meanwhile by the deployment's build.
                current.update_interval = update_interval_of(node)
                return current
            del ai_inference_properties[key]
            taken_out.append(_take_out(current, detach=True))
        if workspace_gone(kg):
            # Its workspace is being deleted (B10.1).
            _orphaned_properties.pop(key, None)
            return None
        if invoker is None:
            logger.warning(
                "update_inference_property_node: no active invoker for deployment %s",
                node_ref(deployment_uri),
            )
            _orphaned_properties[key] = deployment_uri
            return None

        _orphaned_properties.pop(key, None)
        prop_invoker = AIInferencePropertyInvoker(
            uri=node_uri,
            kg_connector=kg,
            update_interval=update_interval_of(node),
            store_lock=_store_lock_of(key),
        )
        invoker.attach(prop_invoker)
        ai_inference_properties[key] = prop_invoker
        return prop_invoker


def remove_inference_property_node(
    node_uri: str, *, kg_connector: SINDITKGConnector
) -> bool:
    """Detach and remove the property invoker for the given URI in the
    workspace ``kg_connector`` is bound to."""
    key = registry_key(kg_connector, node_uri)
    with _property_locks.hold(key):
        with _registry_lock:
            _orphaned_properties.pop(key, None)
            prop_invoker = ai_inference_properties.pop(key, None)
            if prop_invoker is None:
                return False
            taken_out = [_take_out(prop_invoker)]
        _release(taken_out)
    return True


# ---------------------------------------------------------------------------
# Bulk initialisation
# ---------------------------------------------------------------------------


def initialize_ai_inference(
    replace: bool = True,
    batch_size: int = 50,
    async_start: bool = False,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
) -> None:
    """Initialise all AI inference deployments and properties from the KG.

    Deployments are initialised first so their invokers exist when
    inference-property invokers attach to them; one without ``endpointUrl``
    gets none, and the invoker it had stops (BE-39). ``kg_connector`` is
    bound to the caller's workspace: the nodes are read from it and the
    invokers built here read and write through it.
    """
    for node in _iter_nodes_by_class(
        str(AIModelDeployment.CLASS_URI), batch_size, kg_connector
    ):
        update_deployment_invoker(
            node,
            replace=replace,
            async_start=async_start,
            username=username,
            kg_connector=kg_connector,
            reload=True,
        )

    for node in _iter_nodes_by_class(
        str(AIInferenceProperty.CLASS_URI), batch_size, kg_connector
    ):
        update_inference_property_node(
            node,
            replace=replace,
            username=username,
            kg_connector=kg_connector,
            reload=True,
        )


# ---------------------------------------------------------------------------
# On-demand inference
# ---------------------------------------------------------------------------


def _attached_to_named(prop_invoker, deployment_uri, kg) -> bool:
    if not deployment_uri:
        return False
    with _registry_lock:
        named = ai_model_invokers.get(registry_key(kg, deployment_uri))
    return named is not None and prop_invoker.connector is named


def _raise_if_refused(deployment_uri, kg: SINDITKGConnector) -> None:
    """``InferenceFailed`` (422, as for a refusal during a call) if the
    deployment has no invoker because the outbound policy refused its
    endpoint when it was last built (BE-69)."""
    if not deployment_uri:
        return
    with _registry_lock:
        refused = registry_key(kg, deployment_uri) in _refused_deployments
    if refused:
        raise InferenceFailed("The model endpoint is not an allowed destination", 422)


def invoke_and_update(
    property_uri: str,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
) -> dict:
    """Run one inference step immediately for the given ``AIInferenceProperty``.

    Creates transient invokers on the fly when none exist yet. The property
    is read from ``kg_connector`` (bound to the caller's workspace), before
    and after the step. A step that stores no result (the model endpoint
    failed, for example) raises ``InferenceFailed`` (BE-40): the stored value
    is not returned as a new one, nor a value another step stored.

    Returns
    -------
    dict
        ``{ "property_uri": ..., "value": ..., "timestamp": ... }``
    """
    kg = kg_connector
    node = kg.load_node_by_uri(property_uri, depth=2)
    if not isinstance(node, AIInferenceProperty):
        raise NodeNotFound(f"No AIInferenceProperty found at URI: {property_uri}")

    # Ensure property invoker exists (in this workspace)
    prop_invoker = update_inference_property_node(
        node, replace=False, username=username, kg_connector=kg
    )
    deployment_uri = _deployment_uri_from_ref(node.inferenceDeployment)
    if prop_invoker is None:
        _raise_if_refused(deployment_uri, kg)
        raise InferenceFailed(
            f"Could not create a property invoker for {property_uri}. "
            "Ensure the referenced AIModelDeployment has an endpointUrl.",
            400,
        )

    # The deployment invoker of this workspace that the property names now:
    # a property invoker still attached to another one is rebuilt first, so
    # the inputs never go to a model the property no longer uses.
    if not _attached_to_named(prop_invoker, deployment_uri, kg):
        prop_invoker = update_inference_property_node(
            node, replace=True, username=username, kg_connector=kg
        )
    if prop_invoker is None or not _attached_to_named(prop_invoker, deployment_uri, kg):
        _raise_if_refused(deployment_uri, kg)
        raise InferenceFailed(
            f"No active AIModelInvoker for deployment {deployment_uri}", 400
        )
    invoker = prop_invoker.connector

    # Run inference synchronously; InferenceFailed when nothing is stored.
    # The result is this step's, as read back after it was stored.
    stored = prop_invoker.update_value(invoker, node=node, raise_errors=True)
    return {
        "property_uri": property_uri,
        "value": stored["value"],
        "timestamp": stored["timestamp"],
    }
