import threading
from concurrent.futures import ThreadPoolExecutor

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
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util.runtime_registry import LatestOnly, registry_key
from sindit.util.log import logger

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
# Properties waiting for their connection (torn down because its replacement
# could not be built, or not built): (workspace, property URI) -> connection
# URI. They are rebuilt when that connection is built in that workspace, and
# forgotten when it, or they, are deleted or rebuilt otherwise.
_orphaned_properties: dict[tuple[str, str], str] = {}
# Held for every lookup and change of the registries above, never while a
# runtime starts or the knowledge graph is read.
_registry_lock = threading.RLock()

# Thread pool for async connection starts
_connection_pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="conn_init")

# Background starts and property updates, one at a time per registry key; a
# newer request runs after the one in progress, never dropped (BE-42).
_connection_starts = LatestOnly(lambda work: _connection_pool.submit(work))
_property_updates = LatestOnly(lambda work: _connection_pool.submit(work))


def _retire(runtime) -> None:
    """Mark a connector that is no longer registered: it writes no status
    from now on (``Connector.update_connection_status``), so a replaced or
    torn-down instance cannot overwrite its successor's."""
    runtime.retired = True


def _stop_quietly(connector) -> None:
    try:
        connector.stop(no_update_connection_status=True)
    except Exception as e:
        logger.debug(f"Could not stop connector {connector.uri}: {e}")


def update_property_node(
    node: AbstractAssetProperty,
    replace: bool = True,
    async_start: bool = False,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
) -> Property:
    """
    Update or create a property node.

    Args:
        node: The property node to update
        replace: If True, replace existing property
        async_start: If True, start property operations asynchronously
        username: The username to scope vault lookups
        kg_connector: The KG connector bound to the node's workspace
            (``SINDITKGConnector.for_graph``), required. A new property reads
            its connection from it and writes its values through it, so they
            land in that workspace whatever other requests do (BE-01).

    Returns:
        The property instance

    Raises:
        VaultOwnerRequired: if ``username`` (the node's owner, whose vault
            holds its connection's secrets) is missing.
    """
    require_vault_owner(username)
    if async_start:
        return _update_property_async(node, replace, username, kg_connector)
    else:
        return _update_property_sync(node, replace, username, kg_connector)


def _update_property_sync(
    node: AbstractAssetProperty,
    replace: bool,
    username: str | None,
    kg_connector: SINDITKGConnector,
) -> Property:
    """
    Update property synchronously.
    """
    # Warning: connection has to be created before the property.
    # Otherwise, the property will not be attached to the connection
    # or call intialize_connections_and_properties() again
    key = registry_key(kg_connector, node.uri)

    with _registry_lock:
        # Built here, so not again when its old connection is restored.
        _orphaned_properties.pop(key, None)
        old_property: Property = properties.get(key)
        if not replace and old_property is not None:
            if old_property.connector is not None:
                return old_property
        if old_property is not None:
            # Detached before the new one is built, so it reads and writes
            # nothing more (replacing never deletes stored data, BE-17).
            del properties[key]
    if old_property is not None:
        _detach(old_property)

    new_property = create_property(node, username=username, kg_connector=kg_connector)
    if new_property is not None:
        with _registry_lock:
            # Another update of the same property may have registered one
            # meanwhile: the later registration wins, the other is detached.
            previous = properties.get(key)
            properties[key] = new_property
        if previous is not None and previous is not new_property:
            _detach(previous)
    return new_property


def _detach(prop: Property) -> None:
    """Detach ``prop`` from its connection; cleans it up (never deleting
    stored data, BE-17)."""
    connection = prop.connector
    if connection is not None:
        connection.detach(prop)
    else:
        prop.cleanup()
    prop.connector = None


def _update_property_async(
    node: AbstractAssetProperty,
    replace: bool,
    username: str | None,
    kg_connector: SINDITKGConnector,
) -> Property:
    """
    Update property asynchronously in a background thread.
    """
    node_uri = str(node.uri)

    # Skip update if property has no connection - check BEFORE creating thread
    if not hasattr(node, "propertyConnection") or node.propertyConnection is None:
        logger.debug(f"Skipping property update for {node_uri} - no connection defined")
        return None

    def _update():
        try:
            logger.debug(
                f"Starting background update for property {node_uri}, "
                f"class={node.__class__.__name__}"
            )

            _update_property_sync(node, replace, username, kg_connector)
            logger.info(f"Property {node_uri} updated successfully")
        except AttributeError as ae:
            logger.debug(
                f"AttributeError updating property {node_uri}: {ae}", exc_info=True
            )
        except Exception as e:
            logger.debug(f"Error updating property {node_uri}: {e}", exc_info=True)

    # One update at a time per property; an update asked for while one is
    # queued or running runs after it, with its own node (BE-42).
    _property_updates.run(registry_key(kg_connector, node_uri), _update)
    return None  # Async operations don't return the property immediately


def remove_property_node(
    node: AbstractAssetProperty, *, kg_connector: SINDITKGConnector
) -> bool:
    """Detach and forget the runtime of property ``node`` in the workspace
    ``kg_connector`` is bound to; another workspace's property with the same
    URI is left alone."""
    key = registry_key(kg_connector, node.uri)
    with _registry_lock:
        _orphaned_properties.pop(key, None)
        remove_property = properties.pop(key, None)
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
    same URI is left alone."""
    key = registry_key(kg_connector, node.uri)
    with _registry_lock:
        connection: Connector = connections.pop(key, None)
        _forget_orphans_of(key)
        if connection is not None:
            _retire(connection)
    if connection is None:
        return False

    _release_observers(connection)
    _stop_quietly(connection)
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


def _tear_down_connection(key: tuple[str, str]) -> None:
    """A replacement for the connection ``key`` could not be built: stop the
    running connector, so it no longer runs with settings or a secret that
    are not stored any more, and keep its properties as orphans, rebuilt when
    the connection is built again (decision 21, B2.2). Only the workspace in
    ``key``: another workspace's connector with the same URI keeps running."""
    with _registry_lock:
        old = connections.pop(key, None)
        if old is None:
            return
        _retire(old)
    released = _release_observers(old)
    with _registry_lock:
        for prop in released:
            prop_key = (key[0], str(prop.uri))
            if properties.get(prop_key) is prop:
                del properties[prop_key]
                _orphaned_properties[prop_key] = key[1]
    _stop_quietly(old)
    logger.info(f"Connection {key[1]} stopped: its replacement was not built")


def _restore_orphans(
    connection_key: tuple[str, str],
    username: str | None,
    kg_connector: SINDITKGConnector,
) -> None:
    """Rebuild the properties torn down with connection ``connection_key``,
    now that it runs again, from the workspace's knowledge graph."""
    with _registry_lock:
        orphans = [
            key[1]
            for key, uri in _orphaned_properties.items()
            if key[0] == connection_key[0] and uri == connection_key[1]
        ]
    for uri in orphans:
        with _registry_lock:
            # Waits again if it cannot be built now (``create_property``).
            _orphaned_properties.pop((connection_key[0], uri), None)
        try:
            refresh_property(
                uri, replace=False, username=username, kg_connector=kg_connector
            )
        except Exception as e:
            logger.error(f"Property {uri} not rebuilt: {e}")


def replace_connector(new_connector: Connector, old_connector: Connector):
    if new_connector is not None and old_connector is not None:
        with old_connector.observers_lock:
            moved = list(old_connector._observers.values())
            old_connector._observers.clear()
        for property in moved:
            new_connector.attach(property)


# TODO: Add support for other types of properties here
def create_property(
    node: AbstractAssetProperty,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
) -> Property:
    """Build the runtime property for ``node`` and attach it to its connection
    (started first if it is not running). ``kg_connector`` is the connector
    bound to the node's workspace (see ``update_property_node``)."""
    kg = kg_connector
    new_property = None
    if node is not None:
        node_uri = str(node.uri)
        connection_node = node.propertyConnection
        if connection_node is not None:
            connection_uri = str(connection_node.uri)

            if isinstance(connection_node, URIRefNode):
                connection_node: Connection = kg.load_node_by_uri(connection_uri)

            if connection_node is not None:
                # Only a connection of the property's own workspace (BE-12).
                with _registry_lock:
                    connection = connections.get(registry_key(kg, connection_uri))
                if connection is None:
                    # Started with the same workspace: its status writes
                    # and failure saves go there too.
                    connection = update_connection_node(
                        connection_node, username=username, kg_connector=kg
                    )
                if connection is None:
                    # Built when its connection is (``_restore_orphans``).
                    with _registry_lock:
                        _orphaned_properties[
                            registry_key(kg, node_uri)
                        ] = connection_uri
                else:
                    new_property = property_factory.create(
                        key=str(connection_node.type).lower(),
                        uri=node_uri,
                        kg_connector=kg,
                        node=node,
                    )
                    if new_property is not None:
                        connection.attach(new_property)

    return new_property


# TODO: Add support for other types of connections here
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
) -> Connector:
    """
    Update or create a connection node.

    Args:
        node: The connection node to update
        replace: If True, stop and replace existing connection
        async_start: If True, start the connector in a background thread
        kg_connector: The KG connector bound to the node's workspace,
            required. A new connector writes its status through it (a
            connector bound to the same graph), also when its start fails or
            it cannot be created.

    Returns:
        The connector instance (may not be started yet if async_start=True),
        or None if it could not be created (for example, a secret path that is
        not in the owner's vault). Then the connector this workspace had for
        the node is stopped and its properties are kept as orphans, rebuilt
        when the connection is built again.

    Raises:
        VaultOwnerRequired: if ``username`` (the node's owner, whose vault
            holds its secrets) is missing.
    """
    require_vault_owner(username)
    kg = kg_connector
    key = registry_key(kg, node.uri)
    try:
        # If the connection already exists (in this workspace) and replace is
        # False, return the connection
        if not replace:
            with _registry_lock:
                connector: Connector = connections.get(key)
            if connector is not None:
                if not connector.is_connected:
                    _start_connector(key, connector, async_start)
                return connector

        connector = create_connector(node, username=username, kg_connector=kg)
    except Exception as e:
        if isinstance(e, UnresolvedSecret):
            logger.error(f"Connection {node.uri} not created: {e}")
        else:
            logger.error(f"Error updating connection node {node.uri}: {e}")
        # The connector of this workspace it would replace stops, so it does
        # not run on with settings or a secret no longer stored (B2.2).
        _tear_down_connection(key)
        # Only the stored status, in the node's own workspace (``kg``), in one
        # update; nothing is written for a node not stored there (BE-01). If
        # that fails too, the error reaches the caller, as before.
        kg.set_connection_status(str(node.uri), False)
        return None

    with _registry_lock:
        old_connector = connections.get(key)
        connections[key] = connector
        if old_connector is not None:
            _retire(old_connector)
    if old_connector is not None:
        replace_connector(connector, old_connector)
        _stop_quietly(old_connector)

    _start_connector(key, connector, async_start)
    # Properties torn down with an earlier connector of this workspace.
    _restore_orphans(key, username, kg)
    return connector


def _start_connector(key, connector: Connector, async_start: bool) -> None:
    if async_start:
        _start_connector_async(key, connector)
    else:
        _start_connector_sync(key, connector)


def _mark_start_failed(key, connector: Connector) -> None:
    """Mark ``connector``'s stored connection as not connected: only its
    status, through the connector's own KG connector, which is bound to the
    workspace the runtime was created for (``update_connection_node``), and
    only while it is the connector registered under ``key``: a replaced one
    does not overwrite its successor's status (BE-42)."""
    connector.is_connected = False
    with _registry_lock:
        if connections.get(key) is not connector:
            return
    try:
        # Only the isConnected predicate, in one update: no other value of
        # the stored node is read or written back.
        connector.kg_connector.set_connection_status(connector.uri, False)
    except Exception as e:
        logger.error(f"Could not mark connector {connector.uri} as not connected: {e}")


def _start_connector_sync(key, connector: Connector):
    """Start connector synchronously; a failed start is recorded with
    ``_mark_start_failed``. A connector replaced or torn down while it
    started is stopped again."""
    try:
        # Stop the connector first to ensure a fresh start
        try:
            connector.stop(no_update_connection_status=True)
        except Exception as e:
            logger.debug(
                f"Could not stop connector {connector.uri} " f"before starting: {e}"
            )

        connector.start()
    except Exception as e:
        logger.error(f"Error starting connector {connector.uri}: {e}")
        _mark_start_failed(key, connector)
    with _registry_lock:
        current = connections.get(key) is connector
    if not current:
        _stop_quietly(connector)


def _start_connector_async(key, connector: Connector):
    """Start ``connector`` in a background thread, if it is still the one
    registered under ``key`` by then. A start asked for while one is queued
    or running runs after it (only the newest such), so the newest settings
    are the ones that connect and a replaced connector is not started
    (BE-42)."""

    def _start():
        with _registry_lock:
            if connections.get(key) is not connector:
                return
        logger.info(f"Starting connector {connector.uri} in background...")
        _start_connector_sync(key, connector)

    _connection_starts.run(key, _start)


def _iter_nodes_by_class(class_uri: str, batch_size: int, kg: SINDITKGConnector):
    """Yield all nodes of a class by paging with skip/limit, read through
    ``kg`` (the caller's workspace)."""
    skip = 0
    seen = set()
    while True:
        batch = kg.load_nodes_by_class(class_uri, skip=skip, limit=batch_size)
        if not batch:
            break

        for node in batch:
            node_uri = str(getattr(node, "uri", ""))
            if node_uri and node_uri not in seen:
                seen.add(node_uri)
                yield node

        got = len(batch)
        if got < batch_size:
            break
        skip += got


def initialize_connections_and_properties(
    replace: bool = True,
    batch_size: int = 50,
    async_start: bool = False,
    username: str | None = None,
    *,
    kg_connector: SINDITKGConnector,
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
    """
    require_vault_owner(username)
    # First initialize all connections
    not_built = set()
    for node in _iter_nodes_by_class(Connection.CLASS_URI, batch_size, kg_connector):
        connector = update_connection_node(
            node,
            replace=replace,
            async_start=async_start,
            username=username,
            kg_connector=kg_connector,
        )
        if connector is None:
            not_built.add(str(node.uri))

    # Then initialize all properties, except those of connections that were
    # not built now: they wait as orphans of their connection, which was torn
    # down, and are rebuilt when it is built again. Replacing or detaching a
    # property never deletes stored data such as an S3 object (BE-17).
    for node in _iter_nodes_by_class(
        AbstractAssetProperty.CLASS_URI, batch_size, kg_connector
    ):
        connection = getattr(node, "propertyConnection", None)
        if connection is not None and str(connection.uri) in not_built:
            logger.info(
                f"Property {node.uri} not refreshed: its connection was not built"
            )
            continue
        update_property_node(
            node,
            replace=replace,
            async_start=async_start,
            username=username,
            kg_connector=kg_connector,
        )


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
    node: Connection = kg_connector.load_node_by_uri(connection_uri)
    if node is not None:
        update_connection_node(
            node,
            replace=replace,
            async_start=async_start,
            username=username,
            kg_connector=kg_connector,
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
    node: AbstractAssetProperty = kg_connector.load_node_by_uri(property_uri)
    if node is not None:
        update_property_node(
            node,
            replace=replace,
            async_start=async_start,
            username=username,
            kg_connector=kg_connector,
        )
