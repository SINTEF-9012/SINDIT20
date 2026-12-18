import functools
import itertools
import logging
import socket
import threading
from concurrent.futures import Future, InvalidStateError

import paho.mqtt.client as mqtt
from sindit.connectors.connector import Connector
from sindit.connectors.connector_factory import ObjectBuilder
from sindit.util.log import log_error, logger, node_ref
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util.datetime_util import (
    get_current_local_time,
)
from sindit.connectors.connector_factory import connector_factory
from sindit.util import outbound


class _CheckedConnect:
    """For a paho client: connect (and reconnect) only to an allowed address
    of the broker's host, without looking it up again, and directly: never
    through a proxy (paho's ``mqtt_proxy`` from the environment), which
    would resolve the host itself (BE-69)."""

    def _create_socket_connection(self) -> socket.socket:
        source = (self._bind_address, self._bind_port)

        def connect(address, port):
            return socket.create_connection(
                (address, port), timeout=self._connect_timeout, source_address=source
            )

        return outbound.open_connection(self._host, self._port, connect)


@functools.cache
def _checked_client_class(client_class):
    return type(f"Checked{client_class.__name__}", (_CheckedConnect, client_class), {})


class MQTTConnector(Connector):
    """A class representing an MQTT connector.

    Args:
        host (str): The address of the MQTT broker.
            Default is "localhost".
        port (int): The port number of the MQTT broker. Default is 1883.
        topic (str): The topic to subscribe to. Default is "#".
        timeout (int): The timeout value for connecting to the MQTT broker.
            Default is 60 seconds.
        username (str): The username for connecting to the MQTT broker.
        password (str): The password for connecting to the MQTT broker.

    Attributes:
        client (mqtt.Client): The MQTT client instance.
        messages (dict): A dictionary to store subscribed messages.
        thread (threading.Thread): The thread for running the MQTT client loop.

    Methods:
        start(): Start the MQTT client and connect to the broker.
            The connection is started in a separate thread.
        stop(): Stop the MQTT client gracefully.
        subscribe(topic=None): Subscribe to a MQTT topic.
        get_messages(): Get the stored messages.

    """

    id: str = "mqtt"

    # Seconds before paho's network loop runs again after it ended with an
    # exception (BE-54).
    restart_delay: float = 1.0

    def __init__(
        self,
        host: str = "localhost",
        port: int = 1883,
        topic: str = "#",
        timeout: int = 60,
        username: str = None,
        password: str = None,
        uri: str = None,
        kg_connector: SINDITKGConnector = None,
    ):
        super().__init__()

        self.host = host
        self.port = int(port)
        self.topic = topic
        self.timeout = timeout
        self.__username = username
        self.__password = password
        self.client = _checked_client_class(mqtt.Client)(
            mqtt.CallbackAPIVersion.VERSION2
        )
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.on_disconnect = self._on_disconnect

        self.messages = {}  # Dict to store subscribed messages
        self.thread = None
        self._stopping = threading.Event()
        # Held while stop() marks the connector stopping and while the loop
        # thread reconnects, so no reconnect follows a stop.
        self._loop_lock = threading.Lock()
        # Arrival order of messages (``sequence``): timestamps can repeat or
        # go back with the clock.
        self._sequence = itertools.count()
        self._undecodable_topics = set()

        self.uri = f"mqtt://{host}:{port}/"
        if uri is not None:
            self.uri = uri

        self.kg_connector = kg_connector

    def start(self, **kwargs):
        """Start the MQTT client and connect to the broker
        in a separate thread."""
        # Resolved when the broker's answer (or the disconnection) has been
        # written as the status, or when this start fails or is stopped.
        self.handshake = Future()
        self._stopping.clear()
        try:
            self.check_destination()
            if self.__username and self.__password:
                # set user and pwd if provided
                self.client.username_pw_set(self.__username, self.__password)
            self.client.connect(self.host, self.port, self.timeout)
            # A daemon thread wherever it is started (a thread inherits its
            # creator's flag): it must not keep the process alive after the
            # app's shutdown, as the other connectors' threads don't (B7.3).
            self.thread = threading.Thread(target=self._run_loop, daemon=True)
            self.thread.start()
        except BaseException:
            self._end_handshake()
            raise

    def check_destination(self) -> None:
        outbound.check_host(self.host, self.port)

    def _run_loop(self):
        """Run paho's network loop until ``stop``. paho ends the loop when a
        callback raises; it is then logged, and the client reconnects after
        ``restart_delay`` (retried until ``stop``) and the loop runs again
        (BE-54). The new connection matters: paho keeps the packet whose
        handling raised and would handle it again on the old one."""
        while True:
            try:
                self.client.loop_forever()
                return  # disconnected by stop()
            except Exception as e:
                log_error(
                    "Connector %s: MQTT network loop failed, reconnecting",
                    e,
                    node_ref(self.uri),
                )
            if not self._reconnect():
                return

    def _reconnect(self) -> bool:
        """Reconnect until it succeeds (True) or the connector stops (False)."""
        while not self._stopping.wait(self.restart_delay):
            with self._loop_lock:
                if self._stopping.is_set():
                    return False
                try:
                    self.client.reconnect()
                    return True
                except Exception as e:
                    log_error(
                        "Connector %s: reconnecting failed, retrying",
                        e,
                        node_ref(self.uri),
                        level=logging.WARNING,
                    )
        return False

    def _end_handshake(self):
        handshake = self.handshake
        if handshake is not None:
            try:
                handshake.set_result(None)
            except InvalidStateError:
                pass  # ended already

    def stop(self, **kwargs):
        """Stop the MQTT client gracefully."""
        with self._loop_lock:
            self._stopping.set()
        try:
            self.client.loop_stop()
            self.client.disconnect()
            if self.thread is not None:
                self.thread.join()
        finally:
            self._end_handshake()
        logger.info("Connector %s stopped", node_ref(self.uri))

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        logger.info(
            "Connector %s connected to %s:%s with result code %s",
            node_ref(self.uri),
            self.host,
            self.port,
            rc,
        )

        try:
            # paho also calls this for a refused connection (BE-55): the
            # status is then "not connected", and nothing is subscribed.
            refused = getattr(rc, "is_failure", None)
            if refused is None:
                refused = rc != 0
            if refused:
                self.update_connection_status(False)
                return

            # Update the knowledge graph with the new value. A failed write
            # does not keep the properties from subscribing.
            try:
                self.update_connection_status(True)
            except Exception as e:
                log_error(
                    "Connector %s: failed to store the connection status",
                    e,
                    node_ref(self.uri),
                )

            # Subscribe to the topic again after reconnection
            self.observers_lock.acquire()
            try:
                if self._observers is not None:
                    for property in self._observers.values():
                        try:
                            self.subscribe(property.topic)
                        except Exception as e:
                            log_error(
                                "Connector %s: failed to subscribe property %s",
                                e,
                                node_ref(self.uri),
                                node_ref(property.uri),
                            )
            finally:
                self.observers_lock.release()
        except Exception as e:
            # An exception would end paho's network loop (BE-54).
            log_error(
                "Connector %s: failed to handle the CONNACK", e, node_ref(self.uri)
            )
        finally:
            self._end_handshake()

    def _on_disconnect(self, client, userdata, disconnect_flags, rc, properties):
        logger.info(
            "Connector %s disconnected from %s:%s with result code %s",
            node_ref(self.uri),
            self.host,
            self.port,
            rc,
        )

        try:
            # Update the knowledge graph with the new value
            self.update_connection_status(False)
        except Exception as e:
            # An exception would end paho's network loop (BE-54).
            log_error(
                "Connector %s: failed to handle a disconnect", e, node_ref(self.uri)
            )
        finally:
            self._end_handshake()

    def _on_message(self, client, userdata, msg):
        # An exception here would end paho's network loop (BE-54): it is
        # logged, and the next message is handled.
        try:
            topic = msg.topic
            try:
                payload = msg.payload.decode("utf-8")
            except UnicodeDecodeError:
                # Not text (binary data): no property takes a value from it.
                if topic not in self._undecodable_topics:
                    self._undecodable_topics.add(topic)
                    logger.warning(
                        "Connector %s: ignoring messages that are not UTF-8 text "
                        "on topic %s",
                        node_ref(self.uri),
                        topic,
                    )
                return
            # The payload may be personal data or a secret: only its size.
            logger.debug(
                "Connector %s: message of %d bytes on topic %s",
                node_ref(self.uri),
                len(msg.payload),
                topic,
            )
            payload = _number(payload)

            local_timestamp = get_current_local_time()

            self.messages[topic] = {
                "timestamp": local_timestamp,
                "payload": payload,
                "sequence": next(self._sequence),
            }

            # update the values of the properties whose filter matches the topic
            self.notify(topic=topic)
        except Exception as e:
            log_error("Connector %s: failed to handle a message", e, node_ref(self.uri))

    def subscribe(self, topic=None):
        """Subscribe to a topic."""
        if topic is None:
            topic = self.topic
        self.client.subscribe(topic)
        logger.debug(f"Subscribed to {topic}")

    def detach(self, property) -> None:
        """Detach ``property``; its topic filter is unsubscribed when no
        attached property uses it any more (a changed topic, BE-18). Under
        the observers lock, like the subscription in ``attach``."""
        super().detach(property)
        topic = getattr(property, "topic", None)
        if topic is None:
            return
        with self.observers_lock:
            if any(
                getattr(other, "topic", None) == topic
                for other in self._observers.values()
            ):
                return
            try:
                self.client.unsubscribe(topic)
            except Exception as e:
                log_error("Connector %s: failed to unsubscribe", e, node_ref(self.uri))

    def get_messages(self):
        """Get the stored messages.

        Returns:
            dict: A dictionary containing the subscribed messages.
        """
        return self.messages


def _number(payload: str):
    """The payload as an int or a float if it is a number, else unchanged.
    Integers stay exact (no detour through float)."""
    for kind in (int, float):
        try:
            return kind(payload)
        except ValueError:
            pass
    return payload


class MQTTConnectorBuilder(ObjectBuilder):
    """A class for building an MQTT connector instance."""

    def build(
        self, host, port, username, password, uri, kg_connector, **kwargs
    ) -> MQTTConnector:
        connector = MQTTConnector(
            host=host,
            port=port,
            username=username,
            password=password,
            uri=uri,
            kg_connector=kg_connector,
        )
        return connector


connector_factory.register_builder(MQTTConnector.id, MQTTConnectorBuilder())
