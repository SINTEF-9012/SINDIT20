"""The backend exits on the first signal (B7.3).

An MQTT connector's network loop thread kept the process alive after uvicorn
had shut down when it was started from a non-daemon thread (a request's worker
thread, or a pool worker such a thread created: a thread inherits its
creator's daemon flag). That happened after a first start, when no workspace
existed at startup. The loop thread is a daemon thread wherever it is started,
like the other connectors' threads, so it never keeps the interpreter alive;
``stop`` still ends it.

No broker: paho's client is replaced by a fake whose loop runs until
``disconnect``.
"""

import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from sindit.connectors import connector_mqtt
from sindit.connectors.connector_mqtt import MQTTConnector

EX = "http://example.org/b7-3#"
TIMEOUT = 5


class BlockingClient:
    """Stands in for ``paho.mqtt.client.Client``: ``loop_forever`` runs until
    ``disconnect``, as paho's does while the broker is connected."""

    def __init__(self, *args, **kwargs):
        self._disconnected = threading.Event()

    def username_pw_set(self, username, password):
        pass

    def connect(self, host, port, keepalive):
        pass

    def loop_forever(self):
        self._disconnected.wait()

    def loop_stop(self):
        pass

    def disconnect(self):
        self._disconnected.set()

    def subscribe(self, topic):
        pass


class FakeKG:
    def set_connection_status(self, uri, is_connected):
        pass


@pytest.fixture
def connector(monkeypatch):
    monkeypatch.setattr(connector_mqtt.mqtt, "Client", BlockingClient)
    connector = MQTTConnector(uri=EX + "connection", kg_connector=FakeKG())
    yield connector
    connector.stop()


def _start_from_a_non_daemon_thread(connector):
    starter = threading.Thread(target=connector.start, daemon=False)
    starter.start()
    starter.join(TIMEOUT)
    assert not starter.is_alive()


def test_the_network_loop_started_from_a_request_thread_is_a_daemon(connector):
    _start_from_a_non_daemon_thread(connector)

    assert connector.thread.is_alive()
    assert connector.thread.daemon


def test_the_process_exits_while_a_connector_runs():
    """The process ends when its main thread does (after uvicorn's shutdown),
    with a connector started from a non-daemon thread still connected."""
    script = textwrap.dedent(
        f"""
        import sys, threading
        sys.path.insert(0, {str(Path(__file__).parent)!r})
        from sindit.connectors import connector_mqtt
        from test_shutdown_threads import BlockingClient, FakeKG, EX
        connector_mqtt.mqtt.Client = BlockingClient
        connector = connector_mqtt.MQTTConnector(
            uri=EX + "connection", kg_connector=FakeKG()
        )
        connector.check_destination = lambda: None  # no address lookup
        starter = threading.Thread(target=connector.start, daemon=False)
        starter.start()
        starter.join()
        assert connector.thread.is_alive()
        print("running", flush=True)
        """
    )

    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "running"


def test_stop_still_ends_the_network_loop(connector):
    _start_from_a_non_daemon_thread(connector)

    connector.stop()

    assert not connector.thread.is_alive()
