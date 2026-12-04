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
from sindit.connectors.setup_connectors import (
    current_workspace_graph,
    kg_for_workspace,
)
from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.initialize_vault import (
    UnresolvedSecret,
    require_vault_owner,
    resolve_user_secret,
)
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.knowledge_graph.ai_inference_model import AIInferenceProperty
from sindit.util.log import logger

# ---------------------------------------------------------------------------
# Runtime registries
# ---------------------------------------------------------------------------

ai_model_invokers: dict[str, AIModelInvoker] = {}
ai_inference_properties: dict[str, AIInferencePropertyInvoker] = {}

_pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="ai_inf_init")
_running_tasks: set[str] = set()
_tasks_lock = threading.Lock()

# Workspace graph each registered deployment invoker was built in. A failed
# replacement only stops an invoker of the same workspace.
_invoker_workspaces: dict[str, str | None] = {}
# Property invokers detached from a deployment whose replacement failed, with
# that workspace: they are attached again when it is rebuilt there.
_detached_inference_properties: dict[str, tuple[str | None, dict]] = {}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _iter_nodes_by_class(class_uri: str, batch_size: int = 50):
    """Yield all KG nodes of a given class, handling pagination."""
    skip = 0
    seen: set[str] = set()
    while True:
        batch = sindit_kg_connector.load_nodes_by_class(
            class_uri, skip=skip, limit=batch_size
        )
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
) -> AIModelInvoker | None:
    """Create or refresh an ``AIModelInvoker`` for the given deployment node.

    Returns ``None`` silently when ``node.endpointUrl`` is not set — safe to
    call unconditionally after saving any ``AIModelDeployment``.

    ``username`` is the node's owner, whose vault holds ``apiKeyPath``; it is
    required (``VaultOwnerRequired`` otherwise).
    """
    require_vault_owner(username)
    if not node.endpointUrl:
        return None

    # The caller's workspace, captured before any work is handed to a
    # background thread: status writes go to that graph.
    workspace = current_workspace_graph()
    if async_start:
        _update_deployment_invoker_async(node, replace, username, workspace)
        return None
    return _update_deployment_invoker_sync(node, replace, username, workspace)


def _save_inactive(node: AIModelDeployment, workspace: str | None) -> None:
    try:
        node.isActive = False
        kg_for_workspace(workspace).save_node(node)
    except Exception as exc:
        logger.error(
            "update_deployment_invoker: could not save the status of %s: %s",
            node.uri,
            exc,
        )


def _retire_invoker(node_uri: str, workspace: str | None) -> None:
    """Stop and unregister the invoker at ``node_uri`` after its replacement
    failed, if it belongs to ``workspace``. Its property invokers are
    detached and kept for the next successful rebuild in that workspace."""
    old = ai_model_invokers.get(node_uri)
    if old is None:
        return
    if _invoker_workspaces.get(node_uri) != workspace:
        logger.warning(
            "update_deployment_invoker: %s runs for another workspace; left running",
            node_uri,
        )
        return
    del ai_model_invokers[node_uri]
    _invoker_workspaces.pop(node_uri, None)
    observers = dict(old._observers)
    old._observers = {}
    for prop_invoker in observers.values():
        prop_invoker.connector = None
    _detached_inference_properties[node_uri] = (workspace, observers)
    try:
        old.stop()
    except Exception as exc:
        logger.warning(
            "update_deployment_invoker: error stopping %s: %s", node_uri, exc
        )


def _detached_observers(node_uri: str, workspace: str | None) -> dict:
    """Property invokers detached by a failed replacement in ``workspace``
    that are still the registered ones."""
    entry = _detached_inference_properties.get(node_uri)
    if entry is None or entry[0] != workspace:
        return {}
    del _detached_inference_properties[node_uri]
    return {
        uri: prop_invoker
        for uri, prop_invoker in entry[1].items()
        if ai_inference_properties.get(uri) is prop_invoker
    }


def _update_deployment_invoker_sync(
    node: AIModelDeployment,
    replace: bool = True,
    username: str | None = None,
    workspace: str | None = None,
) -> AIModelInvoker | None:
    node_uri = str(node.uri)

    if node_uri in ai_model_invokers and not replace:
        return ai_model_invokers[node_uri]

    # Resolve the API key in the owner's vault only, never the global one
    # (BE-06); secret never stored/logged. A path that is set but not in that
    # vault creates no invoker, so the endpoint is not called without its key;
    # an invoker of this workspace that it replaces is stopped, so it does not
    # keep polling with the previous key, and the deployment is marked
    # inactive in that workspace.
    try:
        api_key = resolve_user_secret(username, node.apiKeyPath)
    except UnresolvedSecret as exc:
        logger.warning(
            "update_deployment_invoker: no invoker for %s: %s", node_uri, exc
        )
        _retire_invoker(node_uri, workspace)
        _save_inactive(node, workspace)
        return None

    # Determine update_interval: prefer node value, fall back to 60 s
    update_interval = 60
    if node.updateInterval if hasattr(node, "updateInterval") else None:
        try:
            update_interval = int(node.updateInterval)  # type: ignore[arg-type]
        except Exception:
            pass

    # Stop the old invoker and collect its attached property invokers (or
    # those a failed replacement in this workspace detached)
    old_observers: dict = _detached_observers(node_uri, workspace)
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
        kg_connector=sindit_kg_connector,
        update_interval=update_interval,
    )

    # Re-attach property invokers that were on the old invoker
    for prop_invoker in old_observers.values():
        invoker.attach(prop_invoker)

    ai_model_invokers[node_uri] = invoker
    _invoker_workspaces[node_uri] = workspace

    try:
        invoker.start()
    except Exception as exc:
        logger.error(
            "update_deployment_invoker: failed to start invoker for %s: %s",
            node_uri,
            exc,
        )
        _save_inactive(node, workspace)

    return invoker


def _update_deployment_invoker_async(
    node: AIModelDeployment,
    replace: bool = True,
    username: str | None = None,
    workspace: str | None = None,
) -> None:
    node_uri = str(node.uri)

    with _tasks_lock:
        if node_uri in _running_tasks:
            logger.debug("update_deployment_invoker: already running for %s", node_uri)
            return
        _running_tasks.add(node_uri)

    def _run():
        try:
            _update_deployment_invoker_sync(node, replace, username, workspace)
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
    _detached_inference_properties.pop(node_uri, None)
    if node_uri not in ai_model_invokers:
        return False
    invoker = ai_model_invokers.pop(node_uri)
    _invoker_workspaces.pop(node_uri, None)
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
) -> AIInferencePropertyInvoker | None:
    """Create or refresh an ``AIInferencePropertyInvoker`` for the given node.

    ``username`` is the node's owner; it is required (``VaultOwnerRequired``
    otherwise), since the deployment it uses may be built here.
    """
    require_vault_owner(username)
    node_uri = str(node.uri)

    if node_uri in ai_inference_properties and not replace:
        return ai_inference_properties[node_uri]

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
        deployment_node = sindit_kg_connector.load_node_by_uri(deployment_uri)
        if not isinstance(deployment_node, AIModelDeployment):
            logger.warning(
                "update_inference_property_node: %s references deployment %s "
                "which was not found or has wrong type",
                node_uri,
                deployment_uri,
            )
            return None
        update_deployment_invoker(deployment_node, replace=False, username=username)

    invoker = ai_model_invokers.get(deployment_uri)
    if invoker is None:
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
        kg_connector=sindit_kg_connector,
    )
    invoker.attach(prop_invoker)
    ai_inference_properties[node_uri] = prop_invoker
    return prop_invoker


def remove_inference_property_node(node_uri: str) -> bool:
    """Detach and remove the property invoker for the given URI."""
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
) -> None:
    """Initialise all AI inference deployments and properties from the KG.

    Deployments with a non-null ``endpointUrl`` are initialised first so
    their invokers exist when inference-property invokers attach to them.
    """
    for node in _iter_nodes_by_class(str(AIModelDeployment.CLASS_URI), batch_size):
        if node.endpointUrl:
            update_deployment_invoker(
                node,
                replace=replace,
                async_start=async_start,
                username=username,
            )

    for node in _iter_nodes_by_class(str(AIInferenceProperty.CLASS_URI), batch_size):
        update_inference_property_node(node, replace=replace, username=username)


# ---------------------------------------------------------------------------
# On-demand inference
# ---------------------------------------------------------------------------


def invoke_and_update(property_uri: str, username: str | None = None) -> dict:
    """Run one inference step immediately for the given ``AIInferenceProperty``.

    Creates transient invokers on the fly when none exist yet.

    Returns
    -------
    dict
        ``{ "property_uri": ..., "value": ..., "timestamp": ... }``
    """
    node = sindit_kg_connector.load_node_by_uri(property_uri, depth=2)
    if not isinstance(node, AIInferenceProperty):
        raise ValueError(f"No AIInferenceProperty found at URI: {property_uri}")

    # Ensure property invoker exists
    prop_invoker = ai_inference_properties.get(property_uri)
    if prop_invoker is None:
        prop_invoker = update_inference_property_node(
            node, replace=False, username=username
        )
    if prop_invoker is None:
        raise RuntimeError(
            f"Could not create a property invoker for {property_uri}. "
            "Ensure the referenced AIModelDeployment has an endpointUrl."
        )

    # Resolve the deployment invoker
    deployment_uri = _deployment_uri_from_ref(node.inferenceDeployment)
    invoker = ai_model_invokers.get(deployment_uri)  # type: ignore[arg-type]
    if invoker is None:
        raise RuntimeError(f"No active AIModelInvoker for deployment {deployment_uri}")

    # Run inference synchronously
    prop_invoker.update_value(invoker)

    # Return the freshly written value
    updated = sindit_kg_connector.load_node_by_uri(property_uri)
    return {
        "property_uri": property_uri,
        "value": updated.propertyValue if updated else None,
        "timestamp": (
            str(updated.propertyValueTimestamp)
            if updated and updated.propertyValueTimestamp
            else None
        ),
    }
