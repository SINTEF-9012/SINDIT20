import contextlib
import contextvars
import logging
import threading
import time
from concurrent.futures import Future, InvalidStateError, ThreadPoolExecutor

from sindit.knowledge_graph.graph_model import (
    AbstractAssetProperty,
    Connection,
)
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.initialize_vault import (
    UnresolvedSecret,
    require_vault_owner,
    resolve_user_secret,
)
from sindit.connectors.connector import Connector
from sindit.connectors.connector import Property
from sindit.knowledge_graph.kg_connector import NodeNotFound, SINDITKGConnector
from sindit.util.runtime_registry import Tickets, registry_key, workspace_gone
from sindit.util.log import account_ref, log_error, logger, node_ref
from sindit.util.outbound import DestinationRefused

from sindit.connectors.connector_factory import connector_factory, property_factory

# TODO: This is a workaround to avoid circular imports
import sindit.connectors.connector_mqtt  # noqa: F401, E402
import sindit.connectors.connector_influxdb  # noqa: F401, E402
import sindit.connectors.connector_postgresql  # noqa: F401, E402
import sindit.connectors.connector_s3  # noqa: F401, E402
import sindit.connectors.property_mqtt  # noqa: F401, E402
import sindit.connectors.property_influxdb  # noqa: F401, E402
import sindit.connectors.property_postgresql  # noqa: F401, E402
import sindit.connectors.property_s3  # noqa: F401, E402

# Runtime registries, keyed by (workspace graph URI, node URI) (``registry_key``,
# BE-12): the same node URI in two workspaces has two independent runtimes,
# and a property attaches only to a connection of its own workspace.
connections: dict[tuple[str, str], Connector] = {}
properties: dict[tuple[str, str], Property] = {}
# Properties waiting for their connection (it was torn down or replaced, or
# could not be built): (workspace, property URI) -> connection URI. They are
# rebuilt from the knowledge graph when that connection is built in that
# workspace, and forgotten when it, or they, are deleted or built otherwise.
_orphaned_properties: dict[tuple[str, str], str] = {}
# Held for every lookup and change of the registries above.
_registry_lock = threading.RLock()

# Thread pool for async connection starts
_connection_pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="conn_init")
# The futures a refresh waits for, collected while it runs
# (``collect_queued_work``): the work it queues in the pool, the starts it
# makes or finds under way (with their handshakes) and the property updates
# under way it relies on (B2.5, X-05).
_queued_work: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "queued_work", default=None
)
# The updates of each property not ended yet, (workspace, property URI) ->
# futures resolved when an update and the work it made (its start with the
# handshake) have ended, for a refresh that finds them under way. An update
# stays listed until its future is resolved (``_pending_update``).
_property_updates: dict[tuple[str, str], list[Future]] = {}
# The same for the updates of each connection.
_connection_updates: dict[tuple[str, str], list[Future]] = {}


def _pending_update(updates: dict, key, ended: Future) -> None:
    """List ``ended`` under ``key`` until it is resolved (under the
    registry lock)."""
    updates.setdefault(key, []).append(ended)

    def unlist(_):
        with _registry_lock:
            pending = updates.get(key)
            if pending is not None and ended in pending:
                pending.remove(ended)
                if not pending:
                    del updates[key]

    ended.add_done_callback(unlist)


def _collect_pending(updates: dict, key) -> None:
    """Collect the updates of ``key`` not ended yet (under the registry
    lock)."""
    for future in updates.get(key, ()):
        _collect(future)


def _collect(future) -> None:
    """Add ``future`` to the work collected in this context, if any."""
    collected = _queued_work.get()
    if collected is not None and isinstance(future, Future):
        collected.append(future)


def _submit(fn) -> None:
    """Queue ``fn`` in the connection pool and collect its future. It runs in
    a copy of this context, so what it starts is collected too."""
    _collect(_connection_pool.submit(contextvars.copy_context().run, fn))


@contextlib.contextmanager
def collect_queued_work(collected: list[Future]):
    """Add to ``collected`` the futures of the work done in this context
    that may end after it returns, as with ``async_start``: queued
    connection starts and property updates, connection starts with their
    handshake (``Connector.handshake``), also those under way that this
    context's requests rely on instead of starting their own. Futures may be
    added until all collected ones have ended."""
    token = _queued_work.set(collected)
    try:
        yield collected
    finally:
        _queued_work.reset(token)


def when_all_ended(collected: list[Future], done) -> None:
    """Call ``done`` once every future in ``collected`` has ended, also those
    added meanwhile (by the work of a future, before it ends). Waits through
    the futures' callbacks: no thread is held while the work runs."""
    lock = threading.Lock()
    state = {"seen": 0, "pending": 0, "called": False}

    def check(future=None):
        with lock:
            if future is not None:
                state["pending"] -= 1
            new = collected[state["seen"] :]
            state["seen"] += len(new)
            state["pending"] += len(new)
            call = state["pending"] == 0 and not state["called"]
            state["called"] = state["called"] or call
        for item in new:
            item.add_done_callback(check)
        if call:
            done()

    check()


def _tracked(ended: Future, fn):
    """Run ``fn``; resolve ``ended`` once it has returned and the work it
    made has ended (its starts with their handshakes, its queued work), so a
    request finding it under way can wait for all of it."""
    work = []
    try:
        with collect_queued_work(work):
            return fn()
    finally:
        when_all_ended(work, lambda: ended.set_result(None))


# The requests that change a connection's or a property's runtime, in the
# order they were made: only the newest may change it (BE-42).
_connection_tickets = Tickets()
_property_tickets = Tickets()


def _retire(runtime) -> None:
    """Mark a connector that is no longer registered: it writes no status
    from now on (``Connector.retire``), so a replaced or torn-down instance
    cannot overwrite its successor's."""
    retire = getattr(runtime, "retire", None)
    if retire is not None:
        retire()
    else:
        runtime.retired = True


# Connectors no longer registered (replaced, removed, never installed) whose
# own ``stop`` raised, by registry key (B12.2): their threads or clients may
# still run, and nothing else refers to them. They write no status and are
# never attached again; ``retry_failed_stops`` calls their ``stop`` again at
# the next refresh of their workspace, at its delete and at the app's
# shutdown. Each is forgotten once a stop of it returns, a retry's or any
# other teardown's (``_stop_quietly``).
_failed_stops: dict[tuple[str, str], list[Connector]] = {}
# The kept connectors (by ``id``) whose stop a retry is calling now; they stay
# listed meanwhile. ``_retry_ended`` is notified when such a call ends.
_retrying: set[int] = set()
_retry_ended = threading.Condition(_registry_lock)
# Those of them whose retry the shutdown no longer waited for: if its stop
# raises, that retry calls ``stop`` once more itself.
_handed_over: set[int] = set()
# Seconds the shutdown's retry waits for retries already under way (a
# startup loading's or a refresh's) to end, so it can try those that failed.
SHUTDOWN_RETRY_WAIT = 10


def _keep_failed_stop(key: tuple[str, str], connector: Connector) -> None:
    with _registry_lock:
        kept = _failed_stops.setdefault(key, [])
        if not any(other is connector for other in kept):
            kept.append(connector)


def _forget_failed_stop(key: tuple[str, str], connector: Connector) -> None:
    """Forget ``connector`` (only that instance) as kept under ``key``."""
    with _registry_lock:
        kept = _failed_stops.get(key)
        if kept is None:
            return
        kept[:] = [other for other in kept if other is not connector]
        if not kept:
            del _failed_stops[key]


def _stop_quietly(key: tuple[str, str], connector) -> None:
    """Stop ``connector``, no longer registered under ``key`` (or about to
    be taken out). One whose stop raises is kept for another try
    (``retry_failed_stops``); one whose stop returns is forgotten, also when
    an earlier stop of it had raised."""
    try:
        connector.stop(no_update_connection_status=True)
    except Exception as e:
        log_error(
            "Could not stop connector %s; it is stopped again later",
            e,
            node_ref(connector.uri),
            level=logging.WARNING,
        )
        _keep_failed_stop(key, connector)
    else:
        _forget_failed_stop(key, connector)


def _end_retry(connector) -> None:
    """The retry of ``connector`` is over (lock held)."""
    _retrying.discard(id(connector))
    _handed_over.discard(id(connector))
    _retry_ended.notify_all()


def retry_failed_stops(graph_uri: str | None = None, wait: float = 0) -> None:
    """Call ``stop`` again on the connectors of workspace ``graph_uri``
    (every workspace's when None) whose stop raised (B12.2): one whose stop
    returns is forgotten, one whose stop raises again stays kept. A connector
    another retry is stopping now is left to it; with ``wait``, that retry
    is waited for up to ``wait`` seconds first, so those it could not stop
    are tried here too (the shutdown). One such retry still under way then
    is handed the last try: if its stop raises, it calls ``stop`` once more
    itself (``_handed_over``). One registered again under its key (a start
    that ended while the app shut down) belongs to the registry and is only
    forgotten here. Never raises; the registry lock is not held during a
    stop."""

    def matching():
        return [
            (key, connector)
            for key, kept in _failed_stops.items()
            if graph_uri is None or key[0] == graph_uri
            for connector in kept
        ]

    def under_way():
        return [c for _, c in matching() if id(c) in _retrying]

    with _registry_lock:
        deadline = time.monotonic() + wait
        while wait and under_way():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Not waited for any longer: the last try is theirs.
                _handed_over.update(id(c) for c in under_way())
                break
            _retry_ended.wait(remaining)
        taken = [(key, c) for key, c in matching() if id(c) not in _retrying]
        _retrying.update(id(connector) for _, connector in taken)
    for key, connector in taken:
        last_try = False
        while True:
            try:
                with _registry_lock:
                    registered = connections.get(key) is connector
                if not registered:
                    connector.stop(no_update_connection_status=True)
            except Exception as e:  # noqa: BLE001
                with _registry_lock:
                    # Decided with the retry's end in one step, so a
                    # shutdown either hands this over first or no longer
                    # finds it under way and tries it itself.
                    again = not last_try and id(connector) in _handed_over
                    if not again:
                        _end_retry(connector)
                if again:
                    last_try = True
                    continue
                log_error(
                    "Connector %s did not stop again",
                    e,
                    node_ref(connector.uri),
                    level=logging.DEBUG,
                )
            else:
                with _registry_lock:
                    _forget_failed_stop(key, connector)
                    _end_retry(connector)
                if not registered:
                    logger.info(
                        "Connector %s stopped on another try", node_ref(connector.uri)
                    )
            break


# Set by the app's shutdown, cleared by its startup (B7.3): no connector
# starts meanwhile.
_shut_down = threading.Event()


def allow_connector_starts() -> None:
    """Let connectors start again (the app's startup)."""
    _shut_down.clear()


def stop_all_connectors() -> None:
    """Stop every registered connector at the app's shutdown (B7.3), each
    through its own ``stop``: an MQTT client disconnects from its broker once
    the message it is handling has been written. Each is taken out of the
    registry under a ticket of its own and retired, as a replaced connector
    is (``_retire_connector``: no status write, so the stored ``isConnected``
    stays and shutdown sends GraphDB nothing; its properties wait to be
    rebuilt with the connection). So an older request does not install or
    start it again, and a start of it under way stops it again when it
    returns, also after a later startup. No connector starts until the next
    startup (``allow_connector_starts``). Connectors whose stop raised
    earlier are stopped again (``retry_failed_stops``). Never raises."""
    with _registry_lock:
        _shut_down.set()
        keys = list(connections)
    for key in keys:
        ticket = _connection_tickets.take(key)
        try:
            with _registry_lock:
                connector = connections.pop(key, None)
                if connector is not None:
                    _retire(connector)
        finally:
            _connection_tickets.release(key, ticket)
        if connector is not None:
            try:
                _retire_connector(key, connector)
            except Exception as e:  # noqa: BLE001
                log_error("Could not stop connector %s", e, node_ref(connector.uri))
    # Also those whose stop raised before (B12.2), after retries under way.
    retry_failed_stops(wait=SHUTDOWN_RETRY_WAIT)


def stop_workspace_connectors(graph_uri: str) -> None:
    """Stop and forget every connector and property of workspace
    ``graph_uri`` (its delete, B10.1), as ``remove_connection_node`` and
    ``remove_property_node`` do for one node: each under a ticket of its own,
    so an update still queued for it does nothing; retired, so no status is
    written. Call after ``close_workspace``: then nothing of the workspace is
    installed again, and a start under way stops its connector again when it
    returns (``_start_and_check``). The workspace's connectors whose stop
    raised earlier are stopped again (``retry_failed_stops``). Its other
    workspaces' runtimes, and another workspace's with the same URIs, are
    left alone."""
    with _registry_lock:
        connection_keys = [key for key in connections if key[0] == graph_uri]
        property_keys = [key for key in properties if key[0] == graph_uri]
    for key in connection_keys:
        ticket = _connection_tickets.take(key)
        try:
            with _registry_lock:
                connection = connections.pop(key, None)
                if connection is not None:
                    _retire(connection)
        finally:
            _connection_tickets.release(key, ticket)
        if connection is not None:
            try:
                _release_observers(connection)
            finally:
                _stop_quietly(key, connection)
            connection.cleanup()
    for key in property_keys:
        ticket = _property_tickets.take(key)
        try:
            with _registry_lock:
                prop = properties.pop(key, None)
        finally:
            _property_tickets.release(key, ticket)
        if prop is not None:
            _detach(prop)
    with _registry_lock:
        for key in [key for key in _orphaned_properties if key[0] == graph_uri]:
            del _orphaned_properties[key]
    # Also those whose stop raised before (B12.2); one that still does not
    # stop is tried again at shutdown.
    retry_failed_stops(graph_uri)


def _load_optional(kg: SINDITKGConnector, uri: str):
    """Node ``uri`` of ``kg``'s workspace, or None if it is not stored
    (``NodeNotFound``); other errors, such as a stored node of an unknown
    class, reach the caller."""
    try:
        return kg.load_node_by_uri(uri)
    except NodeNotFound:
        return None


def update_property_node(
    node: AbstractAssetProperty,
    replace: bool = True,
    async_start: bool = False,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
    reload: bool = False,
) -> Property:
    """
    Update or create a property node.

    Args:
        node: The property node to update
        replace: If True, replace existing property. If False, only make sure
            one runs: nothing is done while another update of the property
            is in progress, which then decides.
        async_start: If True, start property operations asynchronously
        username: The username to scope vault lookups
        kg_connector: The KG connector bound to the node's workspace
            (``SINDITKGConnector.for_graph``), required. A new property reads
            its connection from it and writes its values through it, so they
            land in that workspace whatever other requests do (BE-01).
        reload: If True, build from the node as stored when the update runs
            (refreshes), not from ``node``.

    A later update of the same property (or its deletion) always wins over
    one still queued or running (BE-42). A node without
    ``propertyConnection`` gets no runtime, and the one it had is detached.

    Returns:
        The property instance

    Raises:
        VaultOwnerRequired: if ``username`` (the node's owner, whose vault
            holds its connection's secrets) is missing.
    """
    require_vault_owner(username)
    key = registry_key(kg_connector, node.uri)
    # Resolved when this update and the work it made have ended.
    ended = Future()
    with _registry_lock:
        ticket = _property_tickets.take(key, supersede=replace)
        if ticket is None:
            # A refresh waits for the updates under way instead.
            _collect_pending(_property_updates, key)
        else:
            _pending_update(_property_updates, key, ended)
    if ticket is None:
        logger.debug(f"Property {node_ref(node.uri)} is being updated already")
        return None
    _collect(ended)

    def _update_once():
        try:
            # One update of a property at a time: an older one finishes (and,
            # superseded, gives way) before a newer one attaches.
            with _property_tickets.lock(key):
                return _update_property_sync(
                    key, ticket, node, replace, username, kg_connector, reload
                )
        finally:
            _property_tickets.release(key, ticket)

    def _update():
        return _tracked(ended, _update_once)

    if not async_start:
        return _update()

    def _update_logged():
        try:
            _update()
        except Exception as e:
            # The route has answered already: the log is where it shows
            # (BE-49).
            log_error("Error updating property %s", e, node_ref(key[1]))

    _submit(_update_logged)
    return None  # Async operations don't return the property immediately


def _update_property_sync(
    key: tuple[str, str],
    ticket: int,
    node: AbstractAssetProperty,
    replace: bool,
    username: str | None,
    kg_connector: SINDITKGConnector,
    reload: bool,
) -> Property:
    """Update the property ``key`` for the request holding ``ticket``; a
    request superseded by a newer one changes nothing."""
    if workspace_gone(kg_connector):
        return None  # its workspace was deleted: changes nothing (B10.1)
    # Warning: connection has to be created before the property.
    # Otherwise, the property will not be attached to the connection
    # or call intialize_connections_and_properties() again
    if reload:
        node = _load_optional(kg_connector, key[1])
        if not isinstance(node, AbstractAssetProperty):
            node = None  # deleted meanwhile: no runtime

    with _registry_lock:
        if not _property_tickets.is_current(key, ticket):
            return None
        old_property: Property = properties.get(key)
        if not replace and old_property is not None:
            if old_property.connector is not None:
                return old_property
        # Settled here: built, or waiting again for its connection.
        _orphaned_properties.pop(key, None)
        if old_property is not None:
            # Detached before the new one is built, so it reads and writes
            # nothing more (replacing never deletes stored data, BE-17).
            del properties[key]
    if old_property is not None:
        _detach(old_property)

    if node is None or getattr(node, "propertyConnection", None) is None:
        return None
    return create_property(
        node, username=username, kg_connector=kg_connector, ticket=ticket
    )


def _detach(prop: Property) -> None:
    """Detach ``prop`` from its connection; cleans it up (never deleting
    stored data, BE-17)."""
    connection = prop.connector
    if connection is not None:
        connection.detach(prop)
    else:
        prop.cleanup()
    prop.connector = None


def remove_property_node(
    node: AbstractAssetProperty, *, kg_connector: SINDITKGConnector
) -> bool:
    """Detach and forget the runtime of property ``node`` in the workspace
    ``kg_connector`` is bound to; another workspace's property with the same
    URI is left alone, and an update still queued for it does nothing."""
    key = registry_key(kg_connector, node.uri)
    ticket = _property_tickets.take(key)
    try:
        with _registry_lock:
            _orphaned_properties.pop(key, None)
            remove_property = properties.pop(key, None)
    finally:
        _property_tickets.release(key, ticket)
    if remove_property is None:
        return False
    # If its connection was removed first, this only repeats the cleanup,
    # which never deletes stored data (BE-17).
    _detach(remove_property)
    return True


def remove_connection_node(
    node: Connection, *, kg_connector: SINDITKGConnector
) -> bool:
    """Stop and forget the runtime of connection ``node`` in the workspace
    ``kg_connector`` is bound to; another workspace's connection with the
    same URI is left alone, and an update still queued for it does
    nothing."""
    key = registry_key(kg_connector, node.uri)
    ticket = _connection_tickets.take(key)
    try:
        with _registry_lock:
            connection: Connector = connections.pop(key, None)
            _forget_orphans_of(key)
            if connection is not None:
                _retire(connection)
    finally:
        _connection_tickets.release(key, ticket)
    if connection is None:
        return False

    try:
        _release_observers(connection)
    finally:
        # Also when a property's cleanup raises: it is no longer registered,
        # so nothing else would stop it (B7.4).
        _stop_quietly(key, connection)
    connection.cleanup()
    return True


def _release_observers(connection: Connector) -> list:
    """Clean up and unhook every property of ``connection`` (stops work such
    as S3 upload polling; never deletes stored data, BE-17); returns them."""
    with connection.observers_lock:
        released = list(connection._observers.values())
        connection._observers.clear()
    for prop in released:
        prop.cleanup()
        prop.connector = None
    return released


def _forget_orphans_of(connection_key: tuple[str, str]) -> None:
    """Forget the orphaned properties of a connection (lock held)."""
    graph, connection_uri = connection_key
    for key, uri in list(_orphaned_properties.items()):
        if key[0] == graph and uri == connection_uri:
            del _orphaned_properties[key]


def _retire_connector(connection_key: tuple[str, str], old: Connector) -> None:
    """Stop ``old``, which is no longer registered (replaced or torn down, and
    retired), and keep its properties as orphans of the connection: they are
    rebuilt from the knowledge graph when the connection is built in that
    workspace (decision 21, B2.2). Rebuilding, instead of moving the
    property objects, also fits a connection whose type changed. ``old`` is
    stopped also when that cleanup raises (B7.4): it is no longer
    registered, so nothing else would stop it; the error still reaches the
    caller."""
    try:
        released = _release_observers(old)
        with _registry_lock:
            for prop in released:
                prop_key = (connection_key[0], str(prop.uri))
                if properties.get(prop_key) is prop:
                    del properties[prop_key]
                # Also one still being built: it settles this entry itself.
                _orphaned_properties[prop_key] = connection_key[1]
    finally:
        _stop_quietly(connection_key, old)


def _restore_orphans(
    connection_key: tuple[str, str],
    username: str | None,
    kg_connector: SINDITKGConnector,
) -> None:
    """Rebuild the properties waiting for connection ``connection_key``, now
    that it runs, from the workspace's knowledge graph. One that cannot be
    read now keeps waiting; a deleted one is forgotten."""
    with _registry_lock:
        orphans = [
            key[1]
            for key, uri in _orphaned_properties.items()
            if key[0] == connection_key[0] and uri == connection_key[1]
        ]
    for uri in orphans:
        try:
            # Read when its update runs (under its ticket): a property deleted
            # meanwhile is forgotten, not rebuilt.
            update_property_node(
                URIRefNode(uri=uri),
                replace=False,
                username=username,
                kg_connector=kg_connector,
                reload=True,
            )
        except Exception as e:
            log_error("Property %s not rebuilt", e, node_ref(uri))


# TODO: Add support for other types of properties here
def create_property(
    node: AbstractAssetProperty,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
    ticket: int | None = None,
) -> Property:
    """Build the runtime property for ``node``, attach it to its connection
    of the same workspace (started first if it is not running) and register
    it. ``kg_connector`` is the connector bound to the node's workspace (see
    ``update_property_node``); ``ticket`` is the update's (a newer update
    wins). If the connection cannot be built, the property waits for it."""
    kg = kg_connector
    if node is None or node.propertyConnection is None:
        return None
    node_uri = str(node.uri)
    key = registry_key(kg, node_uri)
    if ticket is None:
        ticket = _property_tickets.take(key)
        try:
            return create_property(
                node, username=username, kg_connector=kg, ticket=ticket
            )
        finally:
            _property_tickets.release(key, ticket)

    connection_node = node.propertyConnection
    connection_uri = str(connection_node.uri)
    connection_key = registry_key(kg, connection_uri)
    if isinstance(connection_node, URIRefNode):
        connection_node: Connection = kg.load_node_by_uri(connection_uri)
    if connection_node is None:
        return None

    def wait_for_connection():
        with _registry_lock:
            if _property_tickets.is_current(key, ticket) and not workspace_gone(kg):
                _orphaned_properties[key] = connection_uri

    # Only a connection of the property's own workspace (BE-12).
    with _registry_lock:
        connection = connections.get(connection_key)
    if connection is None:
        # Started with the same workspace: its status writes go there too.
        connection = update_connection_node(
            connection_node, username=username, kg_connector=kg
        )
    # The connection may be replaced or torn down while the property is
    # attached (outside the lock: attaching may contact the service); then
    # it is built again for the connection registered, a few times at most.
    for _ in range(3):
        if connection is None:
            wait_for_connection()
            return None
        new_property = property_factory.create(
            key=str(connection_node.type).lower(),
            uri=node_uri,
            kg_connector=kg,
            node=node,
        )
        if new_property is None:
            # Does not fit this connection (its type): waits for another.
            wait_for_connection()
            return None
        connection.attach(new_property)
        with _registry_lock:
            current = connections.get(connection_key)
            # A workspace being deleted gets no runtime (B10.1).
            superseded = not _property_tickets.is_current(
                key, ticket
            ) or workspace_gone(kg)
            attached = current is connection and new_property.connector is connection
            if attached and not superseded:
                previous = properties.get(key)
                properties[key] = new_property
                _orphaned_properties.pop(key, None)
        if attached and not superseded:
            if previous is not None and previous is not new_property:
                _detach(previous)
            return new_property
        _detach(new_property)
        if superseded:
            return None
        connection = current
    wait_for_connection()
    return None


def create_connector(
    node: Connection,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
) -> Connector:
    """Build the runtime connector for ``node``. ``kg_connector`` is the
    connector of the node's workspace (see ``update_property_node``); the
    runtime gets a connector bound to its graph for its status writes and
    failed starts, for its whole life."""
    kg = kg_connector
    password = None
    token = None
    connector: Connector = None
    node_uri = None

    if node is not None:
        node_uri = str(node.uri)
        # Only the owner's vault, never the global one (BE-06). A path that is
        # set but not in that vault raises UnresolvedSecret, so the connector
        # is not created and does not connect without its secret; a connector
        # of this workspace it would replace is torn down
        # (``update_connection_node``).
        password = resolve_user_secret(username, node.passwordPath)
        token = resolve_user_secret(username, node.tokenPath)

        connector = connector_factory.create(
            key=str(node.type).lower(),
            host=node.host,
            port=node.port,
            username=node.username,
            password=password,
            uri=node_uri,
            kg_connector=kg.for_graph(kg.get_graph_uri()),
            token=token,
            configuration=node.configuration,
        )
        # A destination the policy refuses builds nothing, as a missing
        # secret does (BE-69).
        connector.check_destination()

        """ if str(node.type).lower() == MQTTConnector.id.lower():
            connector = MQTTConnector(
                host=node.host,
                port=node.port,
                username=node.username,
                password=password,
                uri=node_uri,
                kg_connector=sindit_kg_connector,
            )
        elif str(node.type).lower() == InfluxDBConnector.id.lower():
            connector = InfluxDBConnector(
                host=node.host,
                port=node.port,
                token=token,
                uri=node_uri,
                kg_connector=sindit_kg_connector,
            ) """

    return connector


def update_connection_node(
    node: Connection,
    replace: bool = True,
    async_start: bool = False,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
    reload: bool = False,
) -> Connector:
    """
    Update or create a connection node.

    Args:
        node: The connection node to update
        replace: If True, stop and replace existing connection. If False,
            only make sure one runs: nothing is done while another update of
            the connection is in progress, which then decides.
        async_start: If True, start the connector in a background thread
        kg_connector: The KG connector bound to the node's workspace,
            required. A new connector writes its status through it (a
            connector bound to the same graph), also when its start fails or
            it cannot be created.
        reload: If True, build from the node as stored when the update runs
            (refreshes), not from ``node``.

    A later update of the same connection (or its deletion) always wins over
    one still running: an update superseded before it installs its
    connector, tears down the old one or writes a status does none of these
    (BE-42).

    Returns:
        The connector instance (may not be started yet if async_start=True),
        or None if it could not be created (for example, a secret path that is
        not in the owner's vault). Then the connector this workspace had for
        the node is stopped and its properties wait, rebuilt when the
        connection is built again.

    Raises:
        VaultOwnerRequired: if ``username`` (the node's owner, whose vault
            holds its secrets) is missing.
    """
    require_vault_owner(username)
    key = registry_key(kg_connector, node.uri)
    # Resolved when this update and the start it made (with its handshake)
    # have ended.
    ended = Future()
    with _registry_lock:
        ticket = _connection_tickets.take(key, supersede=replace)
        if ticket is None:
            # Another update of this connection is in progress and decides;
            # a refresh waits for the updates under way and for the start of
            # the connector registered.
            _collect_pending(_connection_updates, key)
            connector = connections.get(key)
            _collect(getattr(connector, "start_ended", None))
            return connector
        _pending_update(_connection_updates, key, ended)
    _collect(ended)

    def _update():
        try:
            return _update_connection(
                key, ticket, node, replace, async_start, username, kg_connector, reload
            )
        finally:
            _connection_tickets.release(key, ticket)

    return _tracked(ended, _update)


def _update_connection(
    key: tuple[str, str],
    ticket: int,
    node: Connection,
    replace: bool,
    async_start: bool,
    username: str | None,
    kg: SINDITKGConnector,
    reload: bool,
) -> Connector:
    if workspace_gone(kg):
        return None  # its workspace was deleted: changes nothing (B10.1)
    if reload:
        node = _load_optional(kg, key[1])
        if not isinstance(node, Connection):
            return None  # deleted meanwhile

    # If the connection already exists (in this workspace) and replace is
    # False, return the connection
    if not replace:
        with _registry_lock:
            connector: Connector = connections.get(key)
        if connector is not None:
            # A start under way (its handshake included) decides whether it
            # is connected: a refresh waits for it.
            _collect(getattr(connector, "start_ended", None))
            if not connector.is_connected:
                _start_connector(key, connector, async_start, unless_connected=True)
            return connector

    try:
        connector = create_connector(node, username=username, kg_connector=kg)
    except Exception as e:
        if isinstance(e, (UnresolvedSecret, DestinationRefused)):
            # Its text (LogSafe) names the secret path, never the secret,
            # and no destination address.
            log_error("Connection %s not created", e, node_ref(node.uri))
        else:
            log_error("Error updating connection node %s", e, node_ref(node.uri))
        with _registry_lock:
            if not _connection_tickets.is_current(key, ticket):
                return None  # a newer update decides
            # The connector of this workspace it would replace stops, so it
            # does not run on with settings or a secret no longer stored
            # (decision 21, B2.2).
            old = connections.pop(key, None)
            if old is not None:
                _retire(old)
            # Only the stored status, in the node's own workspace (``kg``),
            # in one update; nothing is written for a node not stored there
            # (BE-01). Under the lock, so no newer connector's status comes
            # first. If that fails too, the error reaches the caller (after
            # the teardown).
            status_error = None
            try:
                kg.set_connection_status(str(node.uri), False)
            except Exception as err:
                status_error = err
        if old is not None:
            logger.info(
                "Connection %s stopped: its replacement was not built",
                node_ref(node.uri),
            )
            _retire_connector(key, old)
        if status_error is not None:
            raise status_error
        return None

    with _registry_lock:
        # A workspace being deleted gets no runtime (B10.1).
        current = _connection_tickets.is_current(key, ticket) and not workspace_gone(kg)
        if current:
            old_connector = connections.get(key)
            connections[key] = connector
            if old_connector is not None:
                _retire(old_connector)
        else:
            registered = connections.get(key)
    if not current:
        # Never started; a newer update decides (or the workspace is being
        # deleted).
        _stop_quietly(key, connector)
        return registered
    if old_connector is not None:
        # Its properties are rebuilt for the new connector below.
        _retire_connector(key, old_connector)

    _start_connector(key, connector, async_start)
    _restore_orphans(key, username, kg)
    return connector


def _start_connector(
    key, connector: Connector, async_start: bool, unless_connected: bool = False
) -> None:
    """Start ``connector``, at once or in a background thread. One start of a
    connector at a time, reserved from the request until the start has
    finished (``start_lock``): a start asked for while one is queued or
    running does nothing, so a queued duplicate cannot stop a connection the
    first start just made. With ``unless_connected``, a connector found
    connected once the start is reserved is not started again: its earlier
    start (and handshake) ended after the caller checked (B7.1)."""
    start_lock = getattr(connector, "start_lock", None)
    ended = Future()
    with _registry_lock:
        if start_lock is not None and not start_lock.acquire(blocking=False):
            # A refresh waits for the start under way instead (X-05).
            _collect(getattr(connector, "start_ended", None))
            ended = None
        elif unless_connected and connector.is_connected:
            if start_lock is not None:
                start_lock.release()
            ended = None
        else:
            connector.start_ended = ended
    if ended is None:
        logger.debug(f"Connector {node_ref(connector.uri)} is starting already")
        return
    _collect(ended)

    def release():
        # The start is reserved until its handshake has ended: a refresh
        # meanwhile waits for it instead of restarting the connector.
        _end_after_handshake(connector, ended, start_lock)

    if async_start:
        _start_connector_async(key, connector, release)
        return
    try:
        _start_and_check(key, connector)
    finally:
        release()


def _end_after_handshake(connector: Connector, ended: Future, start_lock) -> None:
    """Once the connector's handshake has ended (at once for a connector
    without one, or whose start failed), release ``start_lock`` and resolve
    ``ended``."""

    def end(_=None):
        if start_lock is not None:
            start_lock.release()
        ended.set_result(None)

    handshake = getattr(connector, "handshake", None)
    if isinstance(handshake, Future):
        handshake.add_done_callback(end)
    else:
        end()


def _write_status(connector, is_connected: bool) -> None:
    """Store ``connector``'s status through its own KG connector, unless it
    is retired (checked under its status lock, so the write cannot land
    after it is retired)."""
    status_lock = getattr(connector, "status_lock", None)
    if status_lock is None:
        status_lock = contextlib.nullcontext()
    with status_lock:
        if getattr(connector, "retired", False):
            return
        connector.kg_connector.set_connection_status(connector.uri, is_connected)


def _mark_start_failed(key, connector: Connector) -> None:
    """Mark ``connector``'s stored connection as not connected: only its
    status, through the connector's own KG connector, which is bound to the
    workspace the runtime was created for (``update_connection_node``), and
    only while it is the connector registered under ``key`` and not retired:
    a replaced one does not overwrite its successor's status (BE-42)."""
    connector.is_connected = False
    with _registry_lock:
        if connections.get(key) is not connector:
            return
    try:
        # Only the isConnected predicate, in one update: no other value of
        # the stored node is read or written back.
        _write_status(connector, False)
    except Exception as e:
        log_error(
            "Could not mark connector %s as not connected", e, node_ref(connector.uri)
        )


def _start_connector_sync(key, connector: Connector):
    """Start connector synchronously; a failed start is recorded with
    ``_mark_start_failed``. A connector replaced or torn down while it
    started is stopped again. Does nothing while another start of the
    connector is queued or running (``_start_connector``)."""
    _start_connector(key, connector, async_start=False)


def _start_and_check(key, connector: Connector):
    with _registry_lock:
        if _shut_down.is_set():
            return  # the app has shut down (B7.3)
    try:
        # Stop the connector first to ensure a fresh start
        try:
            connector.stop(no_update_connection_status=True)
        except Exception as e:
            log_error(
                "Could not stop connector %s before starting",
                e,
                node_ref(connector.uri),
                level=logging.DEBUG,
            )

        connector.start()
    except Exception as e:
        log_error("Error starting connector %s", e, node_ref(connector.uri))
        _mark_start_failed(key, connector)
    with _registry_lock:
        current = connections.get(key) is connector and not _shut_down.is_set()
    if not current:
        _stop_quietly(key, connector)


def _start_connector_async(key, connector: Connector, release) -> None:
    """Start ``connector`` in a background thread, if it is still the one
    registered under ``key`` by then: a connector replaced or torn down
    while its start waited is never started (BE-42). ``release`` ends the
    start's reservation when the thread is done."""

    def _start():
        try:
            with _registry_lock:
                if connections.get(key) is not connector:
                    return
            logger.info(
                f"Starting connector {node_ref(connector.uri)} in background..."
            )
            _start_and_check(key, connector)
        finally:
            release()

    try:
        _submit(_start)
    except BaseException:
        release()
        raise


def _iter_nodes_by_class(
    class_uri: str,
    batch_size: int,
    kg: SINDITKGConnector,
    stop: threading.Event | None = None,
):
    """Yield all nodes of a class, read through ``kg`` (the caller's
    workspace) page by page, each page after the last URI read, so a node
    deleted meanwhile does not hide a later one (B7.1). Ends early when
    ``stop`` is set."""
    after = ""
    while stop is None or not stop.is_set():
        batch, uris = kg.load_nodes_by_class_after(
            class_uri, after=after, limit=batch_size
        )
        for node in batch:
            if stop is not None and stop.is_set():
                return
            yield node
        if len(uris) < batch_size:
            return
        after = uris[-1]


def initialize_connections_and_properties(
    replace: bool = True,
    batch_size: int = 50,
    async_start: bool = False,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
    stop: threading.Event | None = None,
):
    """
    Initialize all connections and properties.

    Args:
        replace: If True, replace existing connections
        batch_size: Number of nodes to fetch per batch
        async_start: If True, start connections and properties asynchronously
        username: The username to scope vault lookups
        kg_connector: The KG connector bound to the caller's workspace,
            required: the nodes are read through it, and the connectors and
            properties built keep it (see ``update_property_node``).
        stop: If set, no further node is read or updated (the startup
            loading at shutdown, B7.1).

    Each node is read again when its update runs, so a save made meanwhile
    is not undone by older data.
    """
    require_vault_owner(username)
    # Connectors of the workspace whose stop raised are stopped again (B12.2).
    retry_failed_stops(kg_connector.get_graph_uri())
    # First initialize all connections
    not_built = set()
    for node in _iter_nodes_by_class(
        Connection.CLASS_URI, batch_size, kg_connector, stop
    ):
        connector = update_connection_node(
            node,
            replace=replace,
            async_start=async_start,
            username=username,
            kg_connector=kg_connector,
            reload=True,
        )
        if connector is None:
            not_built.add(str(node.uri))

    # Then initialize all properties, except those of connections that were
    # not built (and are not registered now): they wait for their connection
    # and are rebuilt when it is built. Replacing or detaching a property
    # never deletes stored data such as an S3 object (BE-17).
    for node in _iter_nodes_by_class(
        AbstractAssetProperty.CLASS_URI, batch_size, kg_connector, stop
    ):
        connection = getattr(node, "propertyConnection", None)
        if connection is not None and str(connection.uri) in not_built:
            with _registry_lock:
                waiting = registry_key(kg_connector, connection.uri) not in connections
                if waiting:
                    _orphaned_properties[registry_key(kg_connector, node.uri)] = str(
                        connection.uri
                    )
            if waiting:
                logger.info(
                    "Property %s not refreshed: its connection was not built",
                    node_ref(node.uri),
                )
                continue
        update_property_node(
            node,
            replace=replace,
            async_start=async_start,
            username=username,
            kg_connector=kg_connector,
            reload=True,
        )


# Workspaces whose connections and properties are loaded at the same time at
# startup (B7.1).
STARTUP_WORKERS = 4

# Per workspace graph, resolved when the startup loading of the workspace's
# connections and properties has returned (B7.1): by then each of them is
# built, or its update or start is under way and holds its ticket or
# ``start_lock``. Replaced at each app start. Its own lock: a refresh reads
# it on the event loop.
_startup_loads: dict[str, Future] = {}
_startup_lock = threading.Lock()


def plan_startup_loading(graph_uris) -> dict[str, Future]:
    """Register a startup loading for each workspace graph in ``graph_uris``
    (replacing those of an earlier app start, which are resolved) and return
    them, by graph URI."""
    loads = {uri: _uncancellable() for uri in graph_uris}
    with _startup_lock:
        earlier = list(_startup_loads.values())
        _startup_loads.clear()
        _startup_loads.update(loads)
    for load in earlier:
        _resolve(load)
    return loads


def _uncancellable() -> Future:
    """A future only the loader resolves: a refresh that stops waiting
    cannot cancel it for the others."""
    future = Future()
    future.set_running_or_notify_cancel()
    return future


def startup_loading(graph_uri: str) -> Future | None:
    """The startup loading of workspace ``graph_uri`` (resolved once it has
    returned), or None if none was planned."""
    with _startup_lock:
        return _startup_loads.get(graph_uri)


def _resolve(load: Future | None) -> None:
    if load is not None and not load.done():
        try:
            load.set_result(None)
        except InvalidStateError:
            pass  # resolved meanwhile


def start_all_connections(
    workspaces: list[tuple[str, SINDITKGConnector]],
    *,
    stop: threading.Event,
    loads: dict[str, Future],
) -> None:
    """Start the connections and properties of ``workspaces`` (owner, bound
    connector) at startup, ``STARTUP_WORKERS`` workspaces at a time, as a
    refresh without ``replace`` does (``initialize_connections_and_properties``:
    owner's vault, outbound policy, tickets), with starts queued in the
    connection pool. A workspace that fails is logged and left to the refresh
    routes; nothing is tried again. The load of a workspace in ``loads`` (by
    graph URI) is resolved when its loading has returned or was skipped.
    Workspaces not begun when ``stop`` is set are skipped. Never raises
    (B7.1)."""

    def load(username: str, kg: SINDITKGConnector) -> None:
        try:
            if stop.is_set():
                return
            initialize_connections_and_properties(
                replace=False,
                async_start=True,
                username=username,
                kg_connector=kg,
                stop=stop,
            )
        except Exception as e:  # noqa: BLE001
            log_error(
                "Connections of a workspace of account %s not started at startup",
                e,
                account_ref(username or ""),
            )
        finally:
            _resolve(loads.get(kg.get_graph_uri()))

    pool = ThreadPoolExecutor(STARTUP_WORKERS, thread_name_prefix="connection-start")
    try:
        for username, kg in workspaces:
            pool.submit(load, username, kg)
    finally:
        pool.shutdown(wait=True)
        for future in loads.values():
            _resolve(future)


def refresh_connection(
    connection_uri: str,
    replace: bool = True,
    async_start: bool = False,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
):
    """
    Refresh a specific connection by its URI.

    Args:
        connection_uri: The URI of the connection to refresh
        replace: If True, replace existing connection
        async_start: If True, start the connection asynchronously
        username: The username to scope vault lookups
        kg_connector: The KG connector bound to the caller's workspace (see
            ``initialize_connections_and_properties``)
    """
    retry_failed_stops(kg_connector.get_graph_uri())  # B12.2
    node: Connection = kg_connector.load_node_by_uri(connection_uri)
    if node is not None:
        update_connection_node(
            node,
            replace=replace,
            async_start=async_start,
            username=username,
            kg_connector=kg_connector,
            reload=True,
        )


def refresh_property(
    property_uri: str,
    replace: bool = True,
    async_start: bool = False,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
):
    """
    Refresh a specific property by its URI.

    Args:
        property_uri: The URI of the property to refresh
        replace: If True, replace existing property
        async_start: If True, start the property asynchronously
        username: The username to scope vault lookups
        kg_connector: The KG connector bound to the caller's workspace (see
            ``initialize_connections_and_properties``)
    """
    retry_failed_stops(kg_connector.get_graph_uri())  # B12.2
    node: AbstractAssetProperty = kg_connector.load_node_by_uri(property_uri)
    if node is not None:
        update_property_node(
            node,
            replace=replace,
            async_start=async_start,
            username=username,
            kg_connector=kg_connector,
            reload=True,
        )
