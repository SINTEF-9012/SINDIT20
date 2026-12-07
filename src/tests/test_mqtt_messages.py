"""MQTT messages reach their properties (B3.2).

- BE-19: a numeric payload is written to the knowledge graph like a value
  read from JSON;
- BE-47: a property subscribed with a wildcard filter gets the messages of the
  topics it matches;
- BE-54: an exception while a message or a status is handled is logged and
  paho's network loop goes on; a loop that ends with an exception is started
  again until the connector stops;
- BE-55: a refused CONNACK leaves the connection not connected.

No broker: paho's client is replaced by a fake, and messages are delivered by
calling the connector's callbacks as paho's network thread does.
"""

import json
import threading
import types

import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from sindit.connectors import connector_mqtt
from sindit.connectors.connector_mqtt import MQTTConnector
from sindit.connectors.property_mqtt import MQTTProperty
from sindit.knowledge_graph.graph_model import StreamingProperty

EX = "http://example.org/b3-2#"
TIMEOUT = 5


class FakeClient:
    """Stands in for ``paho.mqtt.client.Client``: no network."""

    def __init__(self, *args, **kwargs):
        self.subscribed = []

    def username_pw_set(self, username, password):
        pass

    def connect(self, host, port, keepalive):
        pass

    def loop_forever(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def subscribe(self, topic):
        self.subscribed.append(topic)


class FakeKG:
    """Stores streaming property nodes by URI, and connection statuses."""

    def __init__(self):
        self.nodes = {}
        self.statuses = []

    def load_node_by_uri(self, uri, **kwargs):
        return self.nodes.get(uri)

    def save_node(self, node, **kwargs):
        self.nodes[str(node.uri)] = node

    def set_connection_status(self, uri, is_connected):
        self.statuses.append(is_connected)


@pytest.fixture
def kg():
    return FakeKG()


@pytest.fixture
def connector(monkeypatch, kg):
    monkeypatch.setattr(connector_mqtt.mqtt, "Client", FakeClient)
    return MQTTConnector(uri=EX + "connection", kg_connector=kg)


def _property(kg, connector, name, topic, path="temperature"):
    uri = EX + name
    kg.nodes[uri] = StreamingProperty(uri=uri, streamingTopic=topic, streamingPath=path)
    prop = MQTTProperty(uri=uri, topic=topic, path_or_code=path, kg_connector=kg)
    connector.attach(prop)
    return prop


def _deliver(connector, topic, payload: bytes):
    message = types.SimpleNamespace(topic=topic, payload=payload)
    connector._on_message(connector.client, None, message)


def _stored(kg, prop):
    node = kg.nodes[prop.uri]
    return node.propertyValue, node.propertyValueTimestamp


# BE-19: numeric, JSON and plain text payloads


def test_a_numeric_payload_is_written_to_the_knowledge_graph(kg, connector):
    prop = _property(kg, connector, "temperature", "factory/temperature")

    _deliver(connector, "factory/temperature", b"21.5")

    value, timestamp = _stored(kg, prop)
    assert float(value) == 21.5
    assert timestamp is not None
    assert timestamp == connector.get_messages()["factory/temperature"]["timestamp"]


def test_each_numeric_message_updates_the_stored_value(kg, connector):
    prop = _property(kg, connector, "temperature", "factory/temperature")

    _deliver(connector, "factory/temperature", b"21.5")
    _deliver(connector, "factory/temperature", b"22")

    assert float(_stored(kg, prop)[0]) == 22.0


def test_a_json_payload_writes_the_value_at_the_path(kg, connector):
    prop = _property(kg, connector, "temperature", "factory/temperature")

    _deliver(connector, "factory/temperature", json.dumps({"temperature": 19}).encode())

    assert float(_stored(kg, prop)[0]) == 19.0


def test_a_text_payload_that_is_not_json_writes_nothing(kg, connector):
    prop = _property(kg, connector, "temperature", "factory/temperature")

    _deliver(connector, "factory/temperature", b"warm")

    assert _stored(kg, prop) == (None, None)


# BE-47: wildcard subscriptions


def test_a_wildcard_property_gets_messages_of_matching_topics(kg, connector):
    single = _property(kg, connector, "single", "sensors/+/temp")
    multi = _property(kg, connector, "multi", "sensors/#")
    exact = _property(kg, connector, "exact", "sensors/a/temp")

    _deliver(connector, "sensors/a/temp", b"1")

    assert float(_stored(kg, single)[0]) == 1.0
    assert float(_stored(kg, multi)[0]) == 1.0
    assert float(_stored(kg, exact)[0]) == 1.0


def test_a_wildcard_property_ignores_topics_it_does_not_match(kg, connector):
    prop = _property(kg, connector, "temp", "sensors/+/temp")

    _deliver(connector, "sensors/a/humidity", b"55")
    _deliver(connector, "other/a/temp", b"7")

    assert _stored(kg, prop) == (None, None)


def test_the_latest_matching_message_wins(kg, connector):
    """Messages on several matching topics: the property holds the value of
    the one received last."""
    prop = _property(kg, connector, "temp", "sensors/+/temp")

    _deliver(connector, "sensors/a/temp", b"1")
    _deliver(connector, "sensors/b/temp", b"2")
    assert float(_stored(kg, prop)[0]) == 2.0

    _deliver(connector, "sensors/a/temp", b"3")
    assert float(_stored(kg, prop)[0]) == 3.0


def test_without_a_received_topic_the_newest_matching_message_is_read(kg, connector):
    """``update_value`` called without the topic just received (not from a
    message) reads the newest message of a topic the filter matches."""
    prop = _property(kg, connector, "temp", "sensors/+/temp")
    _deliver(connector, "sensors/b/temp", b"2")
    _deliver(connector, "sensors/a/humidity", b"55")
    prop.timestamp = None

    prop.update_value(connector)

    assert float(_stored(kg, prop)[0]) == 2.0


# BE-54: exceptions in callbacks


def test_a_binary_payload_does_not_raise_and_later_messages_arrive(kg, connector):
    prop = _property(kg, connector, "temperature", "factory/temperature")

    _deliver(connector, "factory/temperature", b"\xff\xfe\x00binary")
    _deliver(connector, "factory/temperature", b"20")

    assert float(_stored(kg, prop)[0]) == 20.0


def test_a_failing_message_handler_is_logged_not_raised(connector, monkeypatch, caplog):
    def failing_notify(**kwargs):
        raise RuntimeError("observer failure")

    monkeypatch.setattr(connector, "notify", failing_notify)

    _deliver(connector, "factory/temperature", b"20")

    assert "observer failure" in caplog.text


def test_a_failing_status_write_does_not_raise_from_on_connect(
    kg, connector, monkeypatch
):
    def failing(uri, is_connected):
        raise RuntimeError("GraphDB down")

    monkeypatch.setattr(kg, "set_connection_status", failing)
    connector.start()
    connector.thread.join(timeout=TIMEOUT)

    connector._on_connect(connector.client, None, None, 0, None)
    connector._on_disconnect(connector.client, None, None, 0, None)

    assert connector.handshake.done()


def test_the_network_loop_starts_again_after_an_exception(connector, monkeypatch):
    """A loop that ends with an exception runs again; one that returns
    (``disconnect``) ends the thread."""
    monkeypatch.setattr(connector, "restart_delay", 0)
    runs = []

    def loop_forever():
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("callback failure")

    monkeypatch.setattr(connector.client, "loop_forever", loop_forever)

    connector.start()
    connector.thread.join(timeout=TIMEOUT)

    assert not connector.thread.is_alive()
    assert len(runs) == 2


def test_stop_ends_a_loop_waiting_to_start_again(connector, monkeypatch):
    monkeypatch.setattr(connector, "restart_delay", 60)
    failed = threading.Event()

    def loop_forever():
        failed.set()
        raise RuntimeError("callback failure")

    monkeypatch.setattr(connector.client, "loop_forever", loop_forever)

    connector.start()
    assert failed.wait(TIMEOUT)
    connector.stop()

    assert not connector.thread.is_alive()


# BE-55: a refused connection


def test_a_refused_connack_is_not_connected_and_subscribes_nothing(kg, connector):
    _property(kg, connector, "temperature", "factory/temperature")
    connector.client.subscribed.clear()
    connector.start()
    connector.thread.join(timeout=TIMEOUT)

    refused = ReasonCode(PacketTypes.CONNACK, "Not authorized")
    connector._on_connect(connector.client, None, None, refused, None)

    assert connector.is_connected is False
    assert kg.statuses == [False]
    assert connector.client.subscribed == []
    assert connector.handshake.done()
