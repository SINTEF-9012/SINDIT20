"""Runtime invoker for a single AIInferenceProperty.

When ``update_value()`` is called by ``AIModelInvoker.notify()``:

1. Load the ``AIInferenceProperty`` node from the KG.
2. Skip if ``isEnabled`` is ``False``.
3. For each ``(feature_name, property_uri)`` in ``inputMapping``, load
   the corresponding SINDIT property and read its current
   ``propertyValue``.
4. Call ``AIModelInvoker.invoke(input_data)`` with the assembled values.
5. Extract the prediction scalar using ``responseField`` (dot-path), or
   store the full JSON response when ``responseField`` is not set.
6. Write the result to this property's ``propertyValue`` /
   ``propertyValueTimestamp`` via ``update_property_value_to_kg()``.

A step that stores no result raises :class:`InferenceFailed` when the caller
asks for it (on-demand inference, BE-40); a poll logs it. Each read of the
node also sets ``update_interval``, the property's own poll interval
(``updateInterval``, BE-41).
"""

from __future__ import annotations

import contextlib
import json
import math
import threading
from datetime import datetime, timezone

import requests
from rdflib import Literal

from sindit.connectors.connector import Connector, Property
from sindit.knowledge_graph.kg_connector import NodeNotFound, SINDITKGConnector
from sindit.knowledge_graph.sparql_values import InvalidSparqlValue, sparql_iri
from sindit.util.log import log_error, logger, node_ref
from sindit.util.outbound import DestinationRefused

# Poll interval in seconds of a property without a valid ``updateInterval``.
DEFAULT_UPDATE_INTERVAL = 60
# What a step of a replaced or removed invoker answers (409).
_REPLACED = "The inference property or its deployment was replaced meanwhile; try again"
# Shortest poll interval: a smaller positive ``updateInterval`` is raised to
# it, so a property cannot make its deployment call the model continuously.
MIN_UPDATE_INTERVAL = 1


class InferenceFailed(Exception):
    """One inference step stored no result. ``str()`` and ``status_code``
    can go to the client as they are: they name no endpoint, input value or
    error text (those are logged)."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


def update_interval_of(node) -> float:
    """The poll interval in seconds of an ``AIInferenceProperty`` node: its
    ``updateInterval``, at least ``MIN_UPDATE_INTERVAL``; the default when it
    is not set or not a positive number."""
    value = getattr(node, "updateInterval", None)
    if isinstance(value, Literal):
        value = value.toPython()
    if value is None or isinstance(value, bool):
        return DEFAULT_UPDATE_INTERVAL
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        seconds = math.nan
    if not math.isfinite(seconds) or seconds <= 0:
        logger.warning(
            "AIInferenceProperty %s: updateInterval is not a positive number, "
            "using %s s",
            node_ref(getattr(node, "uri", None)),
            DEFAULT_UPDATE_INTERVAL,
        )
        return DEFAULT_UPDATE_INTERVAL
    return max(seconds, MIN_UPDATE_INTERVAL)


def _same_instant(stored, timestamp: datetime) -> bool:
    """Whether the stored ``propertyValueTimestamp`` is ``timestamp``."""
    if isinstance(stored, Literal):
        stored = stored.toPython()
    if isinstance(stored, str):
        try:
            stored = datetime.fromisoformat(stored)
        except ValueError:
            return False
    if not isinstance(stored, datetime) or stored.tzinfo is None:
        return False
    return stored == timestamp


def _extract_by_dotpath(response: dict | list, field_path: str):
    """Traverse a nested dict/list using a dot-separated path.

    Examples
    --------
    >>> _extract_by_dotpath({"predictions": [0.87]}, "predictions.0")
    0.87
    >>> _extract_by_dotpath({"result": {"score": 0.5}}, "result.score")
    0.5
    """
    value = response
    for part in field_path.split("."):
        try:
            if isinstance(value, list):
                value = value[int(part)]
            elif isinstance(value, dict):
                value = value[part]
            else:
                raise TypeError(
                    f"Cannot index into {type(value).__name__} with key '{part}'"
                )
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise ValueError(
                f"responseField '{field_path}': cannot extract at '{part}': {exc}"
            ) from exc
    return value


class AIInferencePropertyInvoker(Property):
    """Observer that runs one inference step and writes the result to the KG.

    Parameters
    ----------
    uri:
        KG URI of the ``AIInferenceProperty`` this invoker manages.
    kg_connector:
        Used to load input properties and save the prediction result.
    update_interval:
        Seconds between two polls of this property (its ``updateInterval``,
        see :func:`update_interval_of`); updated on every read of the node.
    """

    # Set when the registry replaces or removes this invoker (``retire``):
    # it then stores no result.
    retired: bool = False

    def __init__(
        self,
        uri: str,
        kg_connector: SINDITKGConnector,
        update_interval: float = DEFAULT_UPDATE_INTERVAL,
        store_lock=None,
    ):
        self.uri = str(uri)
        self.kg_connector = kg_connector
        self.value = None
        self.update_interval = update_interval
        # Held while this invoker stores a result: retiring it waits for
        # that result only, not for another property's of the same
        # deployment. The registry gives the successive invokers of one
        # property the same lock (``store_lock``), so a new one stores
        # after its predecessor (B6.9).
        self._store_lock = store_lock if store_lock is not None else threading.Lock()

    def retire(self) -> None:
        """Store no result from now on; one this invoker is storing
        finishes first."""
        with self._store_lock:
            self.retired = True

    # ------------------------------------------------------------------
    # Property interface
    # ------------------------------------------------------------------

    def attach(self, connector: Connector) -> None:  # noqa: D401
        """Called by ``Connector.attach()``; no extra setup needed."""
        pass

    def update_value(
        self, connector: Connector, node=None, raise_errors: bool = False, **kwargs
    ) -> dict | None:
        """Run one inference step triggered by the ``AIModelInvoker`` poll.

        ``node`` is the property as read by the caller (on-demand inference,
        which checked its deployment); otherwise it is read here. A step that
        stores no result is logged; with ``raise_errors`` it also raises
        :class:`InferenceFailed` (BE-40), and the stored result is read back
        and returned (``{"value": ..., "timestamp": ...}``), so the caller
        gets this step's result, not one stored by another."""
        try:
            return self._run_step(connector, node, confirm=raise_errors)
        except InferenceFailed:
            if raise_errors:
                raise
            return None

    def _run_step(self, connector: Connector, node, confirm: bool) -> dict | None:
        """One inference step; raises :class:`InferenceFailed` (after logging
        the details) when it stores no result. With ``confirm`` the stored
        result is read back (see ``update_value``)."""
        # Import here to avoid circular imports (invoker ↔ setup ↔ invoker).
        from sindit.ai_inference.ai_model_invoker import AIModelInvoker

        invoker: AIModelInvoker = connector  # type: ignore[assignment]

        # ── 1. Load the AIInferenceProperty node ─────────────────────
        if node is None:
            try:
                node = self.kg_connector.load_node_by_uri(self.uri, depth=2)
            except NodeNotFound:
                node = None
            except Exception as exc:
                log_error(
                    "AIInferencePropertyInvoker %s: cannot load node",
                    exc,
                    node_ref(self.uri),
                )
                raise InferenceFailed(
                    "The inference property could not be read", 503
                ) from None

        if node is None:
            logger.warning(
                "AIInferencePropertyInvoker %s: node not found in KG",
                node_ref(self.uri),
            )
            raise InferenceFailed("AIInferenceProperty not found", 404)

        # Its own poll interval, as stored now (BE-41).
        self.update_interval = update_interval_of(node)

        # Only for the deployment this read of the property names: its inputs
        # never go to a model it no longer uses.
        deployment = getattr(node, "inferenceDeployment", None)
        deployment_uri = getattr(deployment, "uri", deployment)
        if deployment_uri is None or str(deployment_uri) != str(invoker.uri):
            logger.warning(
                "AIInferencePropertyInvoker %s: names another deployment now, "
                "skipping",
                node_ref(self.uri),
            )
            raise InferenceFailed(
                "The inference property names another deployment now", 409
            )

        # ── 2. Respect isEnabled flag ─────────────────────────────────
        if node.isEnabled is False:
            logger.debug(
                "AIInferencePropertyInvoker %s: isEnabled=False, skipping",
                node_ref(self.uri),
            )
            raise InferenceFailed("The inference property is disabled", 409)

        # ── 3. Resolve inputMapping ───────────────────────────────────
        input_mapping = node.inputMapping
        if input_mapping is None:
            input_mapping = {}
        if isinstance(input_mapping, Literal):
            input_mapping = str(input_mapping)
        if isinstance(input_mapping, str):
            try:
                input_mapping = json.loads(input_mapping)
            except Exception as exc:
                log_error(
                    "AIInferencePropertyInvoker %s: invalid inputMapping JSON",
                    exc,
                    node_ref(self.uri),
                )
                raise InferenceFailed(
                    "The inference property's inputMapping is not valid", 422
                ) from None
        if not isinstance(input_mapping, dict):
            logger.error(
                "AIInferencePropertyInvoker %s: inputMapping is a %s, not an object",
                node_ref(self.uri),
                type(input_mapping).__name__,
            )
            raise InferenceFailed(
                "The inference property's inputMapping is not valid", 422
            )

        # Every entry is checked before the first one is read.
        inputs: list = []
        for feature_name, prop_uri in input_mapping.items():
            prop_uri_str = str(prop_uri).strip()  # strip accidental whitespace

            # Guard: reject invalid URIs before hitting SPARQL
            try:
                sparql_iri(prop_uri_str)
                valid = isinstance(prop_uri, (str, Literal))
            except InvalidSparqlValue:
                valid = False
            if not valid or not (
                prop_uri_str.startswith("http") or prop_uri_str.startswith("urn:")
            ):
                # Without the value: it may be anything, a signed URL say
                # (BE-31).
                logger.error(
                    "AIInferencePropertyInvoker %s: inputMapping['%s'] "
                    "is not a valid KG node URI (expected http:// or urn: prefix). "
                    "Update the AIInferenceProperty with the correct property URI.",
                    node_ref(self.uri),
                    feature_name,
                )
                raise InferenceFailed(
                    "The inference property's inputMapping is not valid", 422
                )
            inputs.append((feature_name, prop_uri_str))

        input_data: dict = {}
        for feature_name, prop_uri_str in inputs:
            try:
                prop_node = self.kg_connector.load_node_by_uri(prop_uri_str)
                if prop_node is not None and hasattr(prop_node, "propertyValue"):
                    input_data[feature_name] = prop_node.propertyValue
                else:
                    # The input is named by its feature, not its URI, which
                    # may be any http URI (BE-31).
                    logger.warning(
                        "AIInferencePropertyInvoker %s: input '%s' "
                        "has no propertyValue — using None",
                        node_ref(self.uri),
                        feature_name,
                    )
                    input_data[feature_name] = None
            except NodeNotFound:
                logger.error(
                    "AIInferencePropertyInvoker %s: input '%s' is not stored",
                    node_ref(self.uri),
                    feature_name,
                )
                raise InferenceFailed(
                    "The inference property's inputMapping is not valid", 422
                ) from None
            except Exception as exc:
                log_error(
                    "AIInferencePropertyInvoker %s: failed to load input '%s'",
                    exc,
                    node_ref(self.uri),
                    feature_name,
                )
                raise InferenceFailed(
                    "The inference property's inputs could not be read", 503
                ) from None

        # ── 4. Call the AI model endpoint ─────────────────────────────
        # Not for a replaced or removed invoker: the inputs read meanwhile
        # are not sent to an endpoint it no longer uses (B6.9).
        if self.retired or getattr(invoker, "retired", False):
            logger.debug("AIInferencePropertyInvoker %s: retired", node_ref(self.uri))
            raise InferenceFailed(_REPLACED, 409)
        try:
            response = invoker.invoke(input_data)
        except Exception as exc:
            # The text of an HTTP error quotes the endpoint URL (BE-31).
            log_error(
                "AIInferencePropertyInvoker %s: invoke failed", exc, node_ref(self.uri)
            )
            if isinstance(exc, DestinationRefused):
                raise InferenceFailed(
                    "The model endpoint is not an allowed destination", 422
                ) from None
            if isinstance(
                exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)
            ):
                raise InferenceFailed(
                    "The model endpoint is not reachable", 503
                ) from None
            raise InferenceFailed(
                "The model endpoint did not return a prediction", 502
            ) from None

        # ── 5. Extract result via responseField (or store full response) ──
        response_field = node.responseField
        if response_field:
            try:
                result = _extract_by_dotpath(response, str(response_field))
            except ValueError as exc:
                logger.error(
                    "AIInferencePropertyInvoker %s: %s", node_ref(self.uri), exc
                )
                raise InferenceFailed(
                    "The model response has no value at the responseField", 502
                ) from None
        else:
            result = response
        if result is None:
            logger.error(
                "AIInferencePropertyInvoker %s: the model returned no value",
                node_ref(self.uri),
            )
            raise InferenceFailed("The model endpoint returned no value", 502)

        # ── 6. Persist result to KG ───────────────────────────────────
        timestamp = datetime.now(tz=timezone.utc)
        # Not from a replaced or removed invoker (of the deployment or this
        # property): a late answer of an old endpoint is dropped.
        lock = getattr(invoker, "status_lock", None)
        with lock if lock is not None else contextlib.nullcontext(), self._store_lock:
            if self.retired or getattr(invoker, "retired", False):
                logger.debug(
                    "AIInferencePropertyInvoker %s: retired", node_ref(self.uri)
                )
                raise InferenceFailed(_REPLACED, 409)
            try:
                self.update_property_value_to_kg(
                    self.uri, result, timestamp, raise_errors=True
                )
            except NodeNotFound:
                raise InferenceFailed("AIInferenceProperty not found", 404) from None
            except Exception:
                # Logged by update_property_value_to_kg.
                raise InferenceFailed("The result could not be stored", 503) from None
            # Read back while no other step of this deployment can store one:
            # a write that matched nothing (the data type changed meanwhile)
            # stored no result.
            stored = self._stored_result(timestamp) if confirm else None
        logger.debug(
            "AIInferencePropertyInvoker %s: updated propertyValue", node_ref(self.uri)
        )
        return stored

    def _stored_result(self, timestamp: datetime) -> dict:
        """The stored value, if it is the one stored at ``timestamp``."""
        try:
            stored = self.kg_connector.load_node_by_uri(self.uri)
        except NodeNotFound:
            raise InferenceFailed("AIInferenceProperty not found", 404) from None
        except Exception as exc:
            log_error(
                "AIInferencePropertyInvoker %s: cannot read the result back",
                exc,
                node_ref(self.uri),
            )
            raise InferenceFailed("The result could not be read back", 503) from None
        if not _same_instant(
            getattr(stored, "propertyValueTimestamp", None), timestamp
        ):
            logger.warning(
                "AIInferencePropertyInvoker %s: the result was not stored "
                "(the property changed meanwhile)",
                node_ref(self.uri),
            )
            raise InferenceFailed(
                "The result was not stored: the property changed meanwhile; "
                "try again",
                409,
            )
        return {
            "value": stored.propertyValue,
            "timestamp": str(stored.propertyValueTimestamp),
        }
