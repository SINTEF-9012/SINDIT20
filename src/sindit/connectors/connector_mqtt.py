import threading
from concurrent.futures import Future, InvalidStateError

import paho.mqtt.client as mqtt
from sindit.connectors.connector import Connector
from sindit.connectors.connector_factory import ObjectBuilder
from sindit.util.log import logger
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util.datetime_util import (
    get_current_local_time,
)
from sindit.connectors.connector_factory import connector_factory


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
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.on_disconnect = self._on_disconnect

        self.messages = {}  # Dict to store subscribed messages
        self.thread = None
        self._stopping = threading.Event()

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
            if self.__username and self.__password:
                # set user and pwd if provided
                self.client.username_pw_set(self.__username, self.__password)
            self.client.connect(self.host, self.port, self.timeout)
            self.thread = threading.Thread(target=self._run_loop)
            self.thread.start()
        except BaseException:
            self._end_handshake()
            raise

    def _run_loop(self):
        """Run paho's network loop until ``stop``. paho ends the loop when a
        callback raises; it is then logged and the loop runs again after
        ``restart_delay`` (BE-54)."""
        while True:
            try:
                self.client.loop_forever()
                return  # disconnected by stop()
            except Exception:
                logger.exception(
                    f"Connector {self.uri}: MQTT network loop failed, restarting"
                )
            if self._stopping.wait(self.restart_delay):
                return

    def _end_handshake(self):
        handshake = self.handshake
        if handshake is not None:
            try:
                handshake.set_result(None)
            except InvalidStateError:
                pass  # ended already

    def stop(self, **kwargs):
        """Stop the MQTT client gracefully."""
        self._stopping.set()
        try:
            self.client.loop_stop()
            self.client.disconnect()
            if self.thread is not None:
                self.thread.join()
        finally:
            self._end_handshake()
        logger.info("Connector " + self.uri + " stopped")

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        logger.info(
            "Connector "
            + self.uri
            + " connected to "
            + self.host
            + ":"
            + str(self.port)
            + " with result code "
            + str(rc)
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

            # Update the knowledge graph with the new value
            self.update_connection_status(True)

            # Subscribe to the topic again after reconnection
            self.observers_lock.acquire()
            try:
                if self._observers is not None:
                    for property in self._observers.values():
                        self.subscribe(property.topic)
            finally:
                self.observers_lock.release()
        except Exception:
            # An exception would end paho's network loop (BE-54).
            logger.exception(f"Connector {self.uri}: failed to handle the CONNACK")
        finally:
            self._end_handshake()

    def _on_disconnect(self, client, userdata, disconnect_flags, rc, properties):
        logger.info(
            "Connector "
            + self.uri
            + " disconnected from "
            + self.host
            + ":"
            + str(self.port)
            + " with result code "
            + str(rc)
        )

        try:
            # Update the knowledge graph with the new value
            self.update_connection_status(False)
        except Exception:
            # An exception would end paho's network loop (BE-54).
            logger.exception(f"Connector {self.uri}: failed to handle a disconnect")
        finally:
            self._end_handshake()

    def _on_message(self, client, userdata, msg):
        # An exception here would end paho's network loop (BE-54): it is
        # logged, and the next message is handled.
        try:
            topic = msg.topic
            # A binary payload decodes with replacement characters; it is then
            # neither a number nor JSON, and no property takes a value from it.
            payload = msg.payload.decode("utf-8", errors="replace")
            logger.debug(f"Received message on topic {topic}: {payload}")
            # if payload is number, convert it to float
            try:
                payload = float(payload)
            except ValueError:
                pass

            local_timestamp = get_current_local_time()

            self.messages[topic] = {"timestamp": local_timestamp, "payload": payload}

            # update the values of the properties whose filter matches the topic
            self.notify(topic=topic)
        except Exception:
            logger.exception(f"Connector {self.uri}: failed to handle a message")

    def subscribe(self, topic=None):
        """Subscribe to a topic."""
        if topic is None:
            topic = self.topic
        self.client.subscribe(topic)
        logger.debug(f"Subscribed to {topic}")

    def get_messages(self):
        """Get the stored messages.

        Returns:
            dict: A dictionary containing the subscribed messages.
        """
        return self.messages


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
