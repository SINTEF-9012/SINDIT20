"""A connector whose stop fails is stopped again later (B12.2).

A connector taken out of the registry (deleted, replaced, its workspace
deleted, the app shutting down) is retired and stopped through its own
``stop``. When that stop raised, nothing kept the connector: its threads or
client could run on with nothing to stop them. Now it is kept
(``_failed_stops``, by registry key) and stopped again at the next refresh of
its workspace, at the workspace's delete and at the app's shutdown, until its
stop returns; it writes no status and is never attached again.

The MQTT client is the fake of test_workspace_isolation.py; its
``loop_stop`` raises once, so the first ``stop`` never disconnects.
"""

import threading
import types

import pytest
from fastapi.testclient import TestClient

import tests.test_workspace_delete as workspace_delete
import tests.test_workspace_isolation as isolation
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

api = isolation.api
fresh = isolation.fresh
env = workspace_delete.env

CONNECTION, PROPERTY = isolation.CONNECTION, isolation.PROPERTY


@pytest.fixture(autouse=True)
def _no_failed_stops(request):
    """Each test starts and ends with no connector kept for another stop."""
    if not any(name in request.fixturenames for name in ("fresh", "env")):
        yield
        return
    connectors = request.getfixturevalue("api").connectors
    connectors._failed_stops.clear()
    yield
    connectors._failed_stops.clear()


def _failing_once(connector):
    """Make ``connector``'s client fail its first ``loop_stop`` (so that
    ``stop`` raises before disconnecting); returns a record of the client's
    ``loop_stop`` and ``disconnect`` calls."""
    calls = types.SimpleNamespace(loop_stops=0, disconnects=0)
    client = connector.client
    real_disconnect = client.disconnect

    def loop_stop():
        calls.loop_stops += 1
        if calls.loop_stops == 1:
            raise RuntimeError("loop_stop failed")

    def disconnect():
        calls.disconnects += 1
        real_disconnect()

    client.loop_stop, client.disconnect = loop_stop, disconnect
    return calls


@pytest.fixture
def status_writes(monkeypatch):
    """The connections whose status is written from now on."""
    written = []
    real = SINDITKGConnector.set_connection_status

    def record(self, uri, *args, **kwargs):
        written.append(str(uri))
        return real(self, uri, *args, **kwargs)

    monkeypatch.setattr(SINDITKGConnector, "set_connection_status", record)
    return written


def _start_alices_connection(api):
    isolation._post(
        api, "alice", "/kg/connection", isolation._mqtt_connection("alice.invalid")
    )
    isolation._post(
        api,
        "alice",
        "/kg/streaming_property",
        isolation._streaming_property("alice's"),
    )
    return api.connectors.connections[isolation._key(api, "alice", CONNECTION)]


def test_a_deleted_connection_whose_stop_raised_is_stopped_at_the_next_refresh(
    fresh, status_writes, monkeypatch
):
    """Its network loop runs on after the failed stop and ends at the next
    refresh of the workspace."""
    api = fresh
    isolation._loop_until_disconnected(monkeypatch)
    connector = _start_alices_connection(api)
    assert connector.handshake.result(timeout=isolation.MEET_TIMEOUT) is None
    status_writes.clear()  # the broker's answer
    calls = _failing_once(connector)
    key = isolation._key(api, "alice", CONNECTION)

    isolation._delete(api, "alice", CONNECTION)

    assert calls.disconnects == 0  # the first stop raised
    assert connector.thread.is_alive()
    assert api.connectors._failed_stops == {key: [connector]}
    assert key not in api.connectors.connections

    response = isolation._refresh(api, "alice", "/connections/refresh")
    assert response.status_code == 200, response.text

    assert calls.loop_stops == 2 and calls.disconnects == 1
    connector.thread.join(timeout=isolation.MEET_TIMEOUT)
    assert not connector.thread.is_alive()
    assert api.connectors._failed_stops == {}
    assert key not in api.connectors.connections
    assert connector.retired and connector._observers == {}
    assert CONNECTION not in status_writes


def test_a_replaced_connector_whose_stop_raised_is_stopped_but_not_reattached(
    fresh,
):
    """The property moves to the new connector; the old one, stopped again
    at the next refresh of the workspace, gets nothing back."""
    api = fresh
    old = _start_alices_connection(api)
    calls = _failing_once(old)
    key = isolation._key(api, "alice", CONNECTION)

    isolation._post(
        api,
        "alice",
        "/kg/connection",
        isolation._mqtt_connection("alice-new.invalid"),
        overwrite=True,
    )
    new = api.connectors.connections[key]
    assert new is not old
    assert api.connectors._failed_stops == {key: [old]}

    response = isolation._refresh(
        api, "alice", "/connection/refresh", connection_uri=CONNECTION
    )
    assert response.status_code == 200, response.text

    assert calls.disconnects == 1
    assert api.connectors._failed_stops == {}
    assert old.retired and old._observers == {}
    current = api.connectors.connections[key]
    assert current is not old
    prop = api.connectors.properties[isolation._key(api, "alice", PROPERTY)]
    assert prop.connector is current


def test_a_stop_that_keeps_failing_stays_kept_and_another_workspace_is_left_alone(
    fresh,
):
    """A refresh of Bob's workspace does not touch Alice's kept connector; a
    refresh of hers tries it again, and keeps it while its stop raises."""
    api = fresh
    connector = _start_alices_connection(api)
    key = isolation._key(api, "alice", CONNECTION)
    stops = []

    def failing_stop(**kwargs):
        stops.append(kwargs)
        raise RuntimeError("stop failed")

    connector.stop = failing_stop
    isolation._delete(api, "alice", CONNECTION)
    assert len(stops) == 1

    assert isolation._refresh(api, "bob", "/connections/refresh").status_code == 200
    assert len(stops) == 1

    assert isolation._refresh(api, "alice", "/connections/refresh").status_code == 200
    assert len(stops) == 2
    assert stops[-1] == {"no_update_connection_status": True}
    assert api.connectors._failed_stops == {key: [connector]}


def test_the_app_shutdown_stops_a_connector_whose_stop_raised(fresh, status_writes):
    api = fresh
    with TestClient(api.app):
        for user in isolation.USERS:
            isolation._startup_loading_ended(api, user)
        connector = _start_alices_connection(api)
        calls = _failing_once(connector)
        isolation._delete(api, "alice", CONNECTION)
        assert calls.disconnects == 0
        status_writes.clear()

    assert calls.loop_stops == 2 and calls.disconnects == 1
    assert api.connectors._failed_stops == {}
    assert status_writes == []


def test_a_workspace_delete_stops_its_own_connectors_whose_stop_raised(env):
    """Alice deletes the connection of her workspace ``Plant`` (its stop
    raises), then the workspace: the connector is stopped again; a kept
    connector of her other workspace stays kept."""
    api = env
    key = (api.plant, CONNECTION)
    connector = api.connectors.connections[key]
    calls = _failing_once(connector)
    response = api.client.delete(
        "/kg/node",
        params={"node_uri": CONNECTION},
        headers=workspace_delete._auth(api),
    )
    assert response.status_code == 200, response.text
    assert api.connectors._failed_stops == {key: [connector]}

    other_key = (isolation._key(api, "alice", CONNECTION)[0], CONNECTION)
    assert other_key[0] != api.plant
    other_stops = []

    class Other:
        uri = CONNECTION

        def stop(self, **kwargs):
            other_stops.append(kwargs)
            raise RuntimeError("stop failed")

    other = Other()
    api.connectors._failed_stops[other_key] = [other]

    assert workspace_delete._delete(api, "Plant").status_code == 200

    assert calls.loop_stops == 2 and calls.disconnects == 1
    assert other_stops == []
    assert api.connectors._failed_stops == {other_key: [other]}


def test_a_later_stop_that_returns_forgets_a_failed_one(fresh, monkeypatch):
    """Alice deletes her connection while its start is connecting: the
    delete's stop raises, the start's own stop when it returns succeeds, and
    the connector is no longer kept."""
    api = fresh
    isolation._loop_until_disconnected(monkeypatch)
    pool = isolation.QueuedPool()
    monkeypatch.setattr(api.connectors, "_connection_pool", pool)
    connecting, connect = threading.Event(), threading.Event()
    counted_connect = isolation.FakeMQTTClient.connect

    def slow_connect(client, *args):
        connecting.set()
        assert connect.wait(timeout=isolation.MEET_TIMEOUT)
        counted_connect(client, *args)

    isolation._post(
        api, "alice", "/kg/connection", isolation._mqtt_connection("alice.invalid")
    )
    key = isolation._key(api, "alice", CONNECTION)
    connector = api.connectors.connections[key]
    monkeypatch.setattr(isolation.FakeMQTTClient, "connect", slow_connect)
    start = threading.Thread(target=pool.drain, daemon=True)
    start.start()
    assert connecting.wait(timeout=isolation.MEET_TIMEOUT)
    calls = _failing_once(connector)

    isolation._delete(api, "alice", CONNECTION)
    assert api.connectors._failed_stops == {key: [connector]}

    connect.set()
    start.join(timeout=isolation.MEET_TIMEOUT)
    assert not start.is_alive()
    assert calls.disconnects == 1
    assert api.connectors._failed_stops == {}


@pytest.mark.parametrize(
    "after_the_wait, restarted", [(False, False), (True, False), (True, True)]
)
def test_a_retry_under_way_at_shutdown_is_tried_once_more(
    fresh, monkeypatch, after_the_wait, restarted
):
    """A refresh is stopping a kept connector again when the app shuts down;
    that stop raises after the shutdown's own retry has begun, while the
    shutdown waits for it or once it no longer does (also when the app has
    started again meanwhile). The connector's stop is called once more, and
    it is no longer kept."""
    api = fresh
    if after_the_wait:
        monkeypatch.setattr(api.connectors, "SHUTDOWN_RETRY_WAIT", 0.1)
    key = isolation._key(api, "alice", CONNECTION)
    stopping, release = threading.Event(), threading.Event()
    stops = []

    class Kept:
        uri = CONNECTION

        def stop(self, **kwargs):
            stops.append(kwargs)
            if len(stops) == 1:
                stopping.set()
                assert release.wait(timeout=isolation.MEET_TIMEOUT)
                raise RuntimeError("stop failed")

    kept = Kept()
    api.connectors._failed_stops[key] = [kept]
    retry = threading.Thread(
        target=api.connectors.retry_failed_stops, args=(key[0],), daemon=True
    )
    retry.start()
    assert stopping.wait(timeout=isolation.MEET_TIMEOUT)
    shutdown = threading.Thread(target=api.connectors.stop_all_connectors, daemon=True)
    shutdown.start()
    shutdown.join(timeout=isolation.MEET_TIMEOUT if after_the_wait else 0.2)
    # Waiting for the retry under way, or done waiting.
    assert shutdown.is_alive() is not after_the_wait
    assert len(stops) == 1
    if restarted:
        api.connectors.allow_connector_starts()

    release.set()
    retry.join(timeout=isolation.MEET_TIMEOUT)
    shutdown.join(timeout=isolation.MEET_TIMEOUT)
    assert not shutdown.is_alive()
    assert len(stops) == 2
    assert api.connectors._failed_stops == {}
