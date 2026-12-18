import paho.mqtt.client as mqtt

from sindit.connectors.connector import Connector, Property
from sindit.connectors.connector_mqtt import MQTTConnector
from sindit.connectors.streaming_path import (
    InvalidStreamingPath,
    extract_by_path,
    validate_streaming_path,
)
from sindit.knowledge_graph.graph_model import StreamingProperty

from sindit.util.log import logger, node_ref
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.connectors.connector_factory import ObjectBuilder
from sindit.connectors.connector_factory import property_factory


class MQTTProperty(Property):
    def __init__(
        self, uri, topic, path_or_code, kg_connector: SINDITKGConnector = None
    ):
        self.topic = str(topic)
        self.uri = str(uri)
        self.path_or_code = str(path_or_code)
        self.timestamp = None
        self.sequence = None  # of the message the value was taken from
        self.value = None
        self.kg_connector = kg_connector
        self._invalid_path_logged = False

    def attach(self, connector: Connector) -> None:
        # self.connector = connector
        # connector.attach(self)
        connector.subscribe(str(self.topic))
        # logger.debug(f"Attaching property {self.uri} to connector {connector.uri}")

    def update_value(self, connector: Connector, topic=None, **kwargs) -> None:
        """Take the value of a message on a topic this property's filter
        matches (BE-47): of the message on ``topic`` (the one just received),
        or without ``topic`` of the newest matching message. A numeric payload
        is the value; otherwise the value is read from JSON at the property's
        path. The value is written to the knowledge graph (BE-19)."""
        mqtt_connector: MQTTConnector = connector
        message = self._latest_message(mqtt_connector.get_messages(), topic)
        if message is None:
            return
        if self.sequence == message["sequence"]:
            return  # taken already
        self.sequence = message["sequence"]
        self.timestamp = message["timestamp"]
        value = message["payload"]
        if not isinstance(value, (int, float)):
            value = self._extract_value_from_json(value, self.path_or_code)
            if value is None:
                return
        self.value = value
        self.update_property_value_to_kg(self.uri, self.value, self.timestamp)

    def _matches(self, topic) -> bool:
        try:
            return mqtt.topic_matches_sub(self.topic, topic)
        except ValueError:
            return False  # not a valid filter or topic

    def _latest_message(self, messages: dict, topic=None):
        if topic is not None:
            return messages.get(topic) if self._matches(topic) else None
        matching = [m for t, m in list(messages.items()) if self._matches(t)]
        return max(matching, key=lambda m: m["sequence"], default=None)

    def _extract_value_from_json(self, json_data, path_or_code):
        # The path is a declarative lookup only (see streaming_path). Paths that
        # relied on the removed eval() fallback are plain keys that don't match.
        try:
            validate_streaming_path(path_or_code)
        except InvalidStreamingPath as e:
            self._warn_once(f"ignoring streamingPath: {e}")
            return None
        value = extract_by_path(json_data, path_or_code)
        if value is None:
            self._warn_once(
                "streamingPath matched nothing in the message; paths are keys or "
                "slash-separated segments (e.g. sensor/readings/0/value) and are "
                "never evaluated as expressions"
            )
        return value

    def _warn_once(self, message: str) -> None:
        if not self._invalid_path_logged:
            logger.warning(f"Property {node_ref(self.uri)}: {message}")
            self._invalid_path_logged = True


class MQTTPropertyBuilder(ObjectBuilder):
    def build(self, uri, kg_connector, node, **kwargs) -> MQTTProperty:
        if isinstance(node, StreamingProperty):
            topic = node.streamingTopic
            path_or_code = node.streamingPath
            if topic is None or str(topic) == "":
                # Nothing to subscribe to (paho refuses an empty filter).
                logger.warning(f"Property {node_ref(uri)} has no streaming topic")
                return None

            new_property = MQTTProperty(
                uri=uri,
                topic=topic,
                path_or_code=path_or_code,
                kg_connector=kg_connector,
            )

            return new_property
        else:
            logger.error(
                "Node %s is not a StreamingProperty, cannot create MQTTProperty",
                node_ref(uri),
            )
            return None


property_factory.register_builder(MQTTConnector.id, MQTTPropertyBuilder())
