from __future__ import annotations
from abc import ABC, abstractmethod
from datetime import datetime
import json
import threading
from sindit.common.semantic_knowledge_graph.rdf_model import RDFModel, URIRefNode
from sindit.util.log import log_error, logger, node_ref
from sindit.knowledge_graph.kg_connector import NodeNotFound, SINDITKGConnector


class Connector:
    id: str = None
    _observers: dict = None
    observers_lock = None
    uri: str = None
    kg_connector: SINDITKGConnector = None
    is_connected: bool = False
    # Set when the runtime registry replaces or removes this connector
    # (``retire``): it then writes no status.
    retired: bool = False
    status_lock = None
    # Set by a connector whose ``start`` returns before its status is known
    # (MQTT: when the broker answers): a future resolved once that status is
    # written, or the start failed or was stopped (B2.5, X-05).
    handshake = None
    # Resolved when the connector's latest start has ended, its handshake
    # included (``setup_connectors._start_connector``).
    start_ended = None

    def __init__(self):
        self._observers = {}
        self.observers_lock = threading.Lock()
        # Held while a status is written and while the connector is retired,
        # so no write of a retired connector lands after ``retire`` returns.
        self.status_lock = threading.Lock()
        # Held while the connector starts (setup_connectors): one start at a
        # time.
        self.start_lock = threading.Lock()

    def retire(self) -> None:
        """Mark this connector as replaced or removed: it writes no status
        from now on; a status write in progress finishes first."""
        with self.status_lock:
            self.retired = True

    def attach(self, property: Property) -> None:
        """
        Attach a property to the connector.
        """
        """ if self._observers is None:
            self._observers = {}
        if self.observers_lock is None:
            self.observers_lock = threading.Lock() """

        logger.info(
            "Attaching property %s to connector %s",
            node_ref(property.uri),
            node_ref(self.uri),
        )
        self.observers_lock.acquire()
        try:
            if property.uri not in self._observers:
                self._observers[property.uri] = property
                property.connector = self
                try:
                    property.attach(self)
                except BaseException:
                    # Not attached: a later property with this URI can be.
                    del self._observers[property.uri]
                    property.connector = None
                    raise
        finally:
            self.observers_lock.release()

    def detach(self, property: Property) -> None:
        """
        Detach a property from the connector.
        """
        logger.info(f"Detaching {node_ref(property.uri)} from {node_ref(self.uri)}")

        self.observers_lock.acquire()
        try:
            # Only this object: a replacement attached under the same URI
            # stays.
            if (
                self._observers is not None
                and self._observers.get(property.uri) is property
            ):
                # Call cleanup on the property before detaching
                property.cleanup()
                del self._observers[property.uri]
        finally:
            self.observers_lock.release()

    def notify(self, **kwargs) -> None:
        """
        Notify all attached properties.
        """
        logger.debug(f"Node {node_ref(self.uri)} notifies all attached properties")
        self.observers_lock.acquire()

        try:
            if self._observers is not None:
                for observer in self._observers.values():
                    try:
                        observer.update_value(self, **kwargs)
                    except Exception as e:
                        log_error(
                            "Failed to notify observer %s", e, node_ref(observer.uri)
                        )

        finally:
            self.observers_lock.release()

    @abstractmethod
    def start(self, **kwargs) -> any:
        """
        Start the connector.
        """
        pass

    @abstractmethod
    def stop(self, **kwargs) -> any:
        """
        Stop the connector.
        """
        pass

    def cleanup(self, **kwargs) -> any:
        """
        Cleanup resources used by the connector.
        """
        pass

    def check_destination(self) -> None:
        """Raise ``DestinationRefused`` (``sindit.util.outbound``) if the
        connector's destination is not allowed. Called before the runtime is
        built and in ``start``; a connector type that connects to a
        configured host must override it, and connect through the checked
        addresses where its client allows it (BE-69)."""

    def update_connection_status(self, is_connected: bool) -> None:
        """
        Update the connection status of the connector in the knowledge graph:
        only ``isConnected``, in one update that writes nothing if the
        connection is not stored (deleted). A retired connector (replaced or
        removed) writes nothing.
        """
        with self.status_lock:
            if self.retired:
                return
            self.is_connected = is_connected
            if self.kg_connector is not None:
                self.kg_connector.set_connection_status(self.uri, is_connected)


def _json_text(value) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _json_ready(value):
    """``value`` as JSON holds it: dates as ISO text, and other values JSON
    has no type for (decimals, numpy integers) as text."""
    return json.loads(json.dumps(value, default=_json_text))


class Property(ABC):
    connector: Connector = None
    uri: str = None
    kg_connector: SINDITKGConnector = None

    @abstractmethod
    def update_value(self, connector: Connector, **kwargs) -> None:
        """
        Receive update from connector
        """
        pass

    @abstractmethod
    def attach(self, connector: Connector) -> None:
        """
        Attach a property to the connector.
        """
        pass

    def cleanup(self) -> None:
        """
        Cleanup resources when detaching the property.
        """
        pass

    def update_property_value_to_kg(self, uri, value, timestamp, raise_errors=False):
        """Store ``value`` and ``timestamp`` as the property's value. A
        failure to read or write the node is logged; with ``raise_errors`` it
        is also raised (a node that is not stored: ``NodeNotFound``)."""
        if self.kg_connector is not None:
            # Update the knowledge graph with the new value
            node = None
            try:
                node = self.kg_connector.load_node_by_uri(uri)
            except Exception as e:
                log_error("Failed to load node %s", e, node_ref(uri))
                if raise_errors:
                    raise
            if node is None and raise_errors:
                raise NodeNotFound(f"Node {uri} not found")

            if node is not None:
                data_type = node.propertyDataType

                if isinstance(data_type, URIRefNode):
                    data_type = data_type.uri

                if data_type is not None:
                    data_type = str(data_type)

                if isinstance(value, dict):
                    # Members converted one by one; the value stays JSON
                    # (BE-56).
                    value = _json_ready(
                        {
                            key: RDFModel.reverse_to_type(item, data_type)
                            for key, item in value.items()
                        }
                    )
                    stored = value
                elif isinstance(value, (list, tuple)):
                    # One JSON text, not Python's repr of the list (BE-56).
                    value = stored = json.dumps(_json_ready(list(value)))
                else:
                    stored = RDFModel.typed_literal(value, data_type)
                    value = RDFModel.reverse_to_type(value, data_type)

                node.propertyValue = stored
                node.propertyValueTimestamp = timestamp

                try:
                    # Only these two fields: other fields are as stored when
                    # the update runs, not as loaded above (BE-23). Written
                    # only if the data type the value was converted with is
                    # still stored; else the next value uses the new one.
                    self.kg_connector.update_node_values(
                        node,
                        ["propertyValue", "propertyValueTimestamp"],
                        match_text={"propertyDataType": data_type},
                    )
                    logger.debug(
                        "Property %s saved to KG with value type: %s",
                        node_ref(uri),
                        type(value),
                    )
                except Exception as e:
                    log_error("Failed to save node %s to KG", e, node_ref(uri))
                    if raise_errors:
                        raise

            # Values may be personal data: only their type is logged.
            logger.debug(
                "Property %s updated with a %s value, timestamp %s",
                node_ref(uri),
                type(value).__name__,
                timestamp,
            )

            self.value = value
