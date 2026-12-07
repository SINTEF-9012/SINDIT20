"""Lifecycle management for AI inference invokers.

Mirrors the shape of ``connectors/setup_connectors.py`` without using the
connector factory (AI inference has no type-dispatcher; each deployment
node directly carries its endpoint config).

Runtime state
-------------
``ai_model_invokers``
    ``{ deployment_uri: AIModelInvoker }`` — one invoker per
    ``AIModelDeployment`` node that has a non-null ``endpointUrl``.
``ai_inference_properties``
    ``{ property_uri: AIInferencePropertyInvoker }`` — one invoker per
    ``AIInferenceProperty`` node.

Startup ordering
----------------
Deployments are initialised first so their invokers exist before
inference-property invokers try to attach to them — the same ordering
that ``initialize_connections_and_properties`` uses for connections and
properties.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from sindit.ai_inference.ai_inference_property_invoker import (
    AIInferencePropertyInvoker,
)
from sindit.ai_inference.ai_model_invoker import AIModelInvoker
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.initialize_vault import (
    UnresolvedSecret,
    require_vault_owner,
    resolve_user_secret,
)
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.knowledge_graph.ai_inference_model import AIInferenceProperty
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util.log import logger

# ---------------------------------------------------------------------------
# Runtime registries
# ---------------------------------------------------------------------------

ai_model_invokers: dict[str, AIModelInvoker] = {}
ai_inference_properties: dict[str, AIInferencePropertyInvoker] = {}

_pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="ai_inf_init")
_running_tasks: set[str] = set()
_tasks_lock = threading.Lock()
# Held while an invoker is looked up and registered or replaced, so that two
# workspaces starting the same URI at once cannot both find the slot empty or
# replace each other's invoker (``_foreign``, until B2.2 keys the
# registries by workspace). Re-entrant: a property start may start its
# deployment.
_registry_lock = threading.RLock()


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _kg(kg_connector: SINDITKGConnector | None) -> SINDITKGConnector:
    """The KG connector bound to the node's workspace, given by the request
    that called (BE-01); the shared one for callers that give none yet (until
    B2.1b)."""
    return kg_connector if kg_connector is not None else sindit_kg_connector


def _foreign(runtime, kg: SINDITKGConnector) -> bool:
    """``runtime`` (an invoker found by URI) belongs to another workspace
    than ``kg``. The registries are keyed by URI only until B2.2 (BE-12), so
    the same URI in two workspaces finds one invoker: it is then neither
    used, replaced nor given the other workspace's observers, so no model
    gets another workspace's data and no prediction lands in another
    workspace (BE-01)."""
    own = getattr(runtime, "kg_connector", None)
    return own is None or own.get_graph_uri() != kg.get_graph_uri()


def _iter_nodes_by_class(
    class_uri: str,
    batch_size: int = 50,
    kg_connector: SINDITKGConnector | None = None,
):
    """Yield all KG nodes of a given class, handling pagination."""
    kg = _kg(kg_connector)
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


# ---------------------------------------------------------------------------
# Deployment invoker lifecycle
# ---------------------------------------------------------------------------


def update_deployment_invoker(
    node: AIModelDeployment,
    replace: bool = True,
    async_start: bool = False,
    username: str | None = None,
    kg_connector: SINDITKGConnector | None = None,
) -> AIModelInvoker | None:
    """Create or refresh an ``AIModelInvoker`` for the given deployment node.

    Returns ``None`` silently when ``node.endpointUrl`` is not set — safe to
    call unconditionally after saving any ``AIModelDeployment``.

    ``username`` is the node's owner, whose vault holds ``apiKeyPath``; it is
    required (``VaultOwnerRequired`` otherwise). ``kg_connector`` is bound to
    the node's workspace; a new invoker reads and writes through it.
    """
    require_vault_owner(username)
    if not node.endpointUrl:
        return None

    if async_start:
        _update_deployment_invoker_async(node, replace, username, kg_connector)
        return None
    return _update_deployment_invoker_sync(node, replace, username, kg_connector)


def _update_deployment_invoker_sync(
    node: AIModelDeployment,
    replace: bool = True,
    username: str | None = None,
    kg_connector: SINDITKGConnector | None = None,
) -> AIModelInvoker | None:
    with _registry_lock:
        return _update_deployment_invoker_locked(node, replace, username, kg_connector)


def _update_deployment_invoker_locked(
    node: AIModelDeployment,
    replace: bool,
    username: str | None,
    kg_connector: SINDITKGConnector | None,
) -> AIModelInvoker | None:
    kg = _kg(kg_connector)
    node_uri = str(node.uri)

    existing = ai_model_invokers.get(node_uri)
    if existing is not None and _foreign(existing, kg):
        logger.warning(
            "update_deployment_invoker: %s runs for another workspace; "
            "left unchanged",
            node_uri,
        )
        return None
    if existing is not None and not replace:
        return existing

    # Resolve the API key in the owner's vault only, never the global one
    # (BE-06); secret never stored/logged. A path that is set but not in that
    # vault creates no invoker, so the endpoint is not called without its key.
    # An invoker this would replace keeps running unchanged (with the key it
    # was built with); its teardown waits for workspace isolation (B2.2).
    try:
        api_key = resolve_user_secret(username, node.apiKeyPath)
    except UnresolvedSecret as exc:
        logger.warning(
            "update_deployment_invoker: no invoker for %s: %s", node_uri, exc
        )
        return None

    # Determine update_interval: prefer node value, fall back to 60 s
    update_interval = 60
    if node.updateInterval if hasattr(node, "updateInterval") else None:
        try:
            update_interval = int(node.updateInterval)  # type: ignore[arg-type]
        except Exception:
            pass

    # Stop the old invoker and collect its attached property invokers
    old_observers: dict = {}
    if node_uri in ai_model_invokers:
        old = ai_model_invokers[node_uri]
        old_observers = dict(old._observers)
        try:
            old.stop(no_update_connection_status=True)
        except Exception:
            pass

    invoker = AIModelInvoker(
        deployment_node=node,
        api_key=api_key,
        uri=node_uri,
        kg_connector=kg,
        update_interval=update_interval,
    )

    # Re-attach property invokers that were on the old invoker (of this
    # workspace, see ``_foreign``)
    for prop_invoker in old_observers.values():
        if not _foreign(prop_invoker, kg):
            invoker.attach(prop_invoker)

    ai_model_invokers[node_uri] = invoker

    try:
        invoker.start()
    except Exception as exc:
        logger.error(
            "update_deployment_invoker: failed to start invoker for %s: %s",
            node_uri,
            exc,
        )
        try:
            node.isActive = False
            kg.save_node(node)
        except Exception:
            pass

    return invoker


def _update_deployment_invoker_async(
    node: AIModelDeployment,
    replace: bool = True,
    username: str | None = None,
    kg_connector: SINDITKGConnector | None = None,
) -> None:
    node_uri = str(node.uri)

    with _tasks_lock:
        if node_uri in _running_tasks:
            logger.debug("update_deployment_invoker: already running for %s", node_uri)
            return
        _running_tasks.add(node_uri)

    def _run():
        try:
            _update_deployment_invoker_sync(node, replace, username, kg_connector)
        except Exception as exc:
            logger.error(
                "update_deployment_invoker (async): failed for %s: %s",
                node_uri,
                exc,
            )
        finally:
            with _tasks_lock:
                _running_tasks.discard(node_uri)

    _pool.submit(_run)


def remove_deployment_invoker(node_uri: str) -> bool:
    """Stop and remove the ``AIModelInvoker`` for the given deployment URI."""
    with _registry_lock:
        if node_uri not in ai_model_invokers:
            return False
        invoker = ai_model_invokers.pop(node_uri)
        # Detach and clean up all attached property invokers
        for prop_uri in list(invoker._observers.keys()):
            ai_inference_properties.pop(prop_uri, None)
    try:
        invoker.stop()
    except Exception:
        pass
    return True


# ---------------------------------------------------------------------------
# Inference property lifecycle
# ---------------------------------------------------------------------------


def update_inference_property_node(
    node: AIInferenceProperty,
    replace: bool = True,
    username: str | None = None,
    kg_connector: SINDITKGConnector | None = None,
) -> AIInferencePropertyInvoker | None:
    """Create or refresh an ``AIInferencePropertyInvoker`` for the given node.

    ``username`` is the node's owner; it is required (``VaultOwnerRequired``
    otherwise), since the deployment it uses may be built here.
    ``kg_connector`` is bound to the node's workspace: the deployment is read
    from it and a new invoker reads and writes through it.
    """
    require_vault_owner(username)
    with _registry_lock:
        return _update_inference_property_locked(node, replace, username, kg_connector)


def _update_inference_property_locked(
    node: AIInferenceProperty,
    replace: bool,
    username: str | None,
    kg_connector: SINDITKGConnector | None,
) -> AIInferencePropertyInvoker | None:
    kg = _kg(kg_connector)
    node_uri = str(node.uri)

    existing = ai_inference_properties.get(node_uri)
    if existing is not None and _foreign(existing, kg):
        logger.warning(
            "update_inference_property_node: %s runs for another workspace; "
            "left unchanged",
            node_uri,
        )
        return None
    if existing is not None and not replace:
        return existing

    # Resolve the referenced deployment
    deployment_uri = _deployment_uri_from_ref(node.inferenceDeployment)
    if not deployment_uri:
        logger.debug(
            "update_inference_property_node: %s has no inferenceDeployment, skipping",
            node_uri,
        )
        return None

    # Ensure a deployment invoker exists
    if deployment_uri not in ai_model_invokers:
        deployment_node = kg.load_node_by_uri(deployment_uri)
        if not isinstance(deployment_node, AIModelDeployment):
            logger.warning(
                "update_inference_property_node: %s references deployment %s "
                "which was not found or has wrong type",
                node_uri,
                deployment_uri,
            )
            return None
        update_deployment_invoker(
            deployment_node, replace=False, username=username, kg_connector=kg
        )

    invoker = ai_model_invokers.get(deployment_uri)
    if invoker is None or _foreign(invoker, kg):
        logger.warning(
            "update_inference_property_node: no active invoker for deployment %s",
            deployment_uri,
        )
        return None

    # Detach the old property invoker if present
    if node_uri in ai_inference_properties:
        old = ai_inference_properties[node_uri]
        if old.connector is not None:
            old.connector.detach(old)

    prop_invoker = AIInferencePropertyInvoker(
        uri=node_uri,
        kg_connector=kg,
    )
    invoker.attach(prop_invoker)
    ai_inference_properties[node_uri] = prop_invoker
    return prop_invoker


def remove_inference_property_node(node_uri: str) -> bool:
    """Detach and remove the property invoker for the given URI."""
    with _registry_lock:
        if node_uri not in ai_inference_properties:
            return False
        prop_invoker = ai_inference_properties.pop(node_uri)
    if prop_invoker.connector is not None:
        prop_invoker.connector.detach(prop_invoker)
    return True


# ---------------------------------------------------------------------------
# Bulk initialisation
# ---------------------------------------------------------------------------


def initialize_ai_inference(
    replace: bool = True,
    batch_size: int = 50,
    async_start: bool = False,
    username: str | None = None,
    kg_connector: SINDITKGConnector | None = None,
) -> None:
    """Initialise all AI inference deployments and properties from the KG.

    Deployments with a non-null ``endpointUrl`` are initialised first so
    their invokers exist when inference-property invokers attach to them.
    ``kg_connector`` is bound to the caller's workspace: the nodes are read
    from it and the invokers built here read and write through it.
    """
    for node in _iter_nodes_by_class(
        str(AIModelDeployment.CLASS_URI), batch_size, kg_connector
    ):
        if node.endpointUrl:
            update_deployment_invoker(
                node,
                replace=replace,
                async_start=async_start,
                username=username,
                kg_connector=kg_connector,
            )

    for node in _iter_nodes_by_class(
        str(AIInferenceProperty.CLASS_URI), batch_size, kg_connector
    ):
        update_inference_property_node(
            node, replace=replace, username=username, kg_connector=kg_connector
        )


# ---------------------------------------------------------------------------
# On-demand inference
# ---------------------------------------------------------------------------


def invoke_and_update(
    property_uri: str,
    username: str | None = None,
    kg_connector: SINDITKGConnector | None = None,
) -> dict:
    """Run one inference step immediately for the given ``AIInferenceProperty``.

    Creates transient invokers on the fly when none exist yet. The property
    is read from ``kg_connector`` (bound to the caller's workspace), before
    and after the step.

    Returns
    -------
    dict
        ``{ "property_uri": ..., "value": ..., "timestamp": ... }``
    """
    kg = _kg(kg_connector)
    node = kg.load_node_by_uri(property_uri, depth=2)
    if not isinstance(node, AIInferenceProperty):
        raise ValueError(f"No AIInferenceProperty found at URI: {property_uri}")

    # Ensure property invoker exists (``None`` for one of another workspace)
    prop_invoker = update_inference_property_node(
        node, replace=False, username=username, kg_connector=kg
    )
    if prop_invoker is None:
        raise RuntimeError(
            f"Could not create a property invoker for {property_uri}. "
            "Ensure the referenced AIModelDeployment has an endpointUrl."
        )

    # Resolve the deployment invoker
    deployment_uri = _deployment_uri_from_ref(node.inferenceDeployment)
    invoker = ai_model_invokers.get(deployment_uri)  # type: ignore[arg-type]
    if invoker is None or _foreign(invoker, kg):
        raise RuntimeError(f"No active AIModelInvoker for deployment {deployment_uri}")

    # Run inference synchronously
    prop_invoker.update_value(invoker)

    # Return the freshly written value
    updated = kg.load_node_by_uri(property_uri)
    return {
        "property_uri": property_uri,
        "value": updated.propertyValue if updated else None,
        "timestamp": (
            str(updated.propertyValueTimestamp)
            if updated and updated.propertyValueTimestamp
            else None
        ),
    }
