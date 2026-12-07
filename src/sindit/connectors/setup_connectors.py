import threading
from concurrent.futures import ThreadPoolExecutor

from sindit.knowledge_graph.graph_model import (
    AbstractAssetProperty,
    Connection,
)
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.initialize_vault import (
    UnresolvedSecret,
    require_vault_owner,
    resolve_user_secret,
)
from sindit.connectors.connector import Connector
from sindit.connectors.connector import Property
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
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


connections = {}
properties = {}

# Thread pool for async connection starts
_connection_pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="conn_init")

# Global task trackers to prevent duplicate background tasks
_running_connection_tasks = set()
_running_property_tasks = set()
_tasks_lock = threading.Lock()


def update_property_node(
    node: AbstractAssetProperty,
    replace: bool = True,
    async_start: bool = False,
    username: str | None = None,
    kg_connector: SINDITKGConnector | None = None,
) -> Property:
    """
    Update or create a property node.

    Args:
        node: The property node to update
        replace: If True, replace existing property
        async_start: If True, start property operations asynchronously
        username: The username to scope vault lookups
        kg_connector: The KG connector bound to the node's workspace
            (``SINDITKGConnector.for_graph``). A new property reads its
            connection from it and writes its values through it, so they land
            in that workspace whatever graph later requests select (BE-01).
            Without it, the shared connector is used, whose graph is the last
            one a request selected (callers not migrated yet, B2.1).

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
    replace: bool = True,
    username: str | None = None,
    kg_connector: SINDITKGConnector | None = None,
) -> Property:
    """
    Update property synchronously.
    """
    # Warning: connection has to be created before the property.
    # Otherwise, the property will not be attached to the connection
    # or call intialize_connections_and_properties() again
    node_uri = str(node.uri)
    new_property = None

    if replace or node_uri not in properties:
        # Remove the old property if it exists
        if node_uri in properties:
            old_property: Property = properties[node_uri]
            connection = old_property.connector
            if connection is not None:
                connection.detach(old_property)
            del properties[node_uri]
        # Create a new property
        new_property = create_property(
            node, username=username, kg_connector=kg_connector
        )
        if new_property is not None:
            properties[node_uri] = new_property
        return new_property
    else:
        # In case replace is False
        # Just refresh the connection
        old_property: Property = properties[node_uri]
        connection = old_property.connector
        if connection is None:
            new_property = create_property(
                node, username=username, kg_connector=kg_connector
            )
            if new_property is not None:
                properties[node_uri] = new_property
                del old_property
                return new_property

        return old_property


def _update_property_async(
    node: AbstractAssetProperty,
    replace: bool = True,
    username: str | None = None,
    kg_connector: SINDITKGConnector | None = None,
) -> Property:
    """
    Update property asynchronously in a background thread.
    """
    node_uri = str(node.uri)

    # Skip update if property has no connection - check BEFORE creating thread
    if not hasattr(node, "propertyConnection") or node.propertyConnection is None:
        logger.debug(f"Skipping property update for {node_uri} - no connection defined")
        return None

    # Check if already running
    with _tasks_lock:
        if node_uri in _running_property_tasks:
            logger.debug(f"Property update already running for {node_uri}")
            return None
        _running_property_tasks.add(node_uri)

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
        finally:
            with _tasks_lock:
                _running_property_tasks.discard(node_uri)
            logger.debug(f"Cleaned up background task for {node_uri}")

    # Submit to the connection pool (reusing for properties too)
    _connection_pool.submit(_update)
    return None  # Async operations don't return the property immediately


def remove_property_node(node: AbstractAssetProperty):
    node_uri = str(node.uri)
    if node_uri in properties:
        remove_property: Property = properties[node_uri]

        connection = remove_property.connector
        if connection is not None:
            connection.detach(remove_property)
        else:
            # Its connection was removed first; cleanup is safe to repeat and
            # never deletes stored data (BE-17).
            remove_property.cleanup()
        del properties[node_uri]
        return True
    return False


def remove_connection_node(node: Connection):
    node_uri = str(node.uri)
    if node_uri in connections:
        connection: Connector = connections[node_uri]

        connection.observers_lock.acquire()
        try:
            for property in connection._observers.values():
                # Stops work such as S3 upload polling; never deletes
                # stored data (BE-17).
                property.cleanup()
                property.connector = None
        finally:
            connection.observers_lock.release()

        connection.stop()
        connection.cleanup()
        del connections[node_uri]
        return True
    return False


def replace_connector(new_connector: Connector, old_connector: Connector):
    if new_connector is not None and old_connector is not None:
        old_connector.observers_lock.acquire()
        try:
            if old_connector._observers is not None:
                for property in old_connector._observers.values():
                    new_connector.attach(property)
        finally:
            old_connector.observers_lock.release()


# TODO: Add support for other types of properties here
def create_property(
    node: AbstractAssetProperty,
    username: str | None = None,
    kg_connector: SINDITKGConnector | None = None,
) -> Property:
    """Build the runtime property for ``node`` and attach it to its connection
    (started first if it is not running). ``kg_connector`` is the connector
    bound to the node's workspace (see ``update_property_node``); without it
    the shared connector is used."""
    kg = kg_connector if kg_connector is not None else sindit_kg_connector
    new_property = None
    if node is not None:
        node_uri = str(node.uri)
        connection_node = node.propertyConnection
        if connection_node is not None:
            connection_uri = str(connection_node.uri)

            if isinstance(connection_node, URIRefNode):
                connection_node: Connection = kg.load_node_by_uri(connection_uri)

            if connection_node is not None:
                if connection_uri not in connections:
                    # Started with the same workspace: its status writes
                    # and failure saves go there too.
                    connection = update_connection_node(
                        connection_node, username=username, kg_connector=kg
                    )
                else:
                    connection = connections[connection_uri]
                if connection is not None:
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
    kg_connector: SINDITKGConnector | None = None,
) -> Connector:
    """Build the runtime connector for ``node``. ``kg_connector`` is the
    connector of the node's workspace (see ``update_property_node``); the
    runtime gets a connector bound to its graph for its status writes and
    failed starts, for its whole life. Every request path passes it; a direct
    call without it binds the runtime to the shared connector's current
    graph (until B2.1b makes the parameter required)."""
    kg = kg_connector if kg_connector is not None else sindit_kg_connector
    password = None
    token = None
    connector: Connector = None
    node_uri = None

    if node is not None:
        node_uri = str(node.uri)
        # Only the owner's vault, never the global one (BE-06). A path that is
        # set but not in that vault raises UnresolvedSecret, so the connector
        # is not created and does not connect without its secret. A connector
        # this would replace keeps running unchanged (with the secret it was
        # built with); its teardown waits for workspace isolation (B2.2).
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
    kg_connector: SINDITKGConnector | None = None,
) -> Connector:
    """
    Update or create a connection node.

    Args:
        node: The connection node to update
        replace: If True, stop and replace existing connection
        async_start: If True, start the connector in a background thread
        kg_connector: The KG connector bound to the node's workspace. A new
            connector writes its status through it, also when its start
            fails. Without it (direct calls only; every request path passes
            it), the new connector is bound to the shared connector's current
            graph, until B2.1b makes the parameter required.

    Returns:
        The connector instance (may not be started yet if async_start=True),
        or None if it could not be created (for example, a secret path that is
        not in the owner's vault)

    Raises:
        VaultOwnerRequired: if ``username`` (the node's owner, whose vault
            holds its secrets) is missing.
    """
    require_vault_owner(username)
    kg = kg_connector if kg_connector is not None else sindit_kg_connector
    try:
        node_uri = str(node.uri)

        # If the connection already exists and replace is False,
        # return the connection
        if node_uri in connections and not replace:
            connector: Connector = connections[node_uri]
            if connector is not None and not connector.is_connected:
                if async_start:
                    _start_connector_async(connector)
                else:
                    _start_connector_sync(connector)
            return connector

        connector = create_connector(node, username=username, kg_connector=kg)
        if connector is not None:
            if node_uri in connections:
                old_connector = connections[node_uri]

                try:
                    old_connector.stop()
                except Exception:
                    pass

                replace_connector(connector, old_connector)
                del old_connector

            connections[node_uri] = connector

            if async_start:
                _start_connector_async(connector)
            else:
                _start_connector_sync(connector)

            return connector
    except UnresolvedSecret as e:
        # Nothing was built and nothing written: a connector this would
        # replace keeps running (decision 21), and the node is not saved
        # through the shared KG connector, whose graph may have changed
        # since the node was loaded.
        logger.error(f"Connection {node.uri} not created: {e}")
        return None
    except Exception as e:
        logger.error(f"Error updating connection node {node.uri}: {e}")

        # Change the isConnected property to False
        if node is not None:
            node.isConnected = False
            kg.save_node(node)

    return None


def _mark_start_failed(connector: Connector) -> None:
    """Mark ``connector``'s stored connection as not connected: only its
    status, through the connector's own KG connector, which is bound to the
    workspace the runtime was created for (``update_connection_node``). The
    node of the request that asked for the start is not written: the runtime
    reused for its URI may belong to another workspace until B2.2 (BE-12),
    and the shared KG connector may point at another workspace by the time a
    queued start fails (BE-01)."""
    connector.is_connected = False
    try:
        # Only the isConnected predicate, in one update: no other value of
        # the stored node is read or written back.
        connector.kg_connector.set_connection_status(connector.uri, False)
    except Exception as e:
        logger.error(f"Could not mark connector {connector.uri} as not connected: {e}")


def _start_connector_sync(connector: Connector):
    """Start connector synchronously; a failed start is recorded with
    ``_mark_start_failed``."""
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
        _mark_start_failed(connector)


def _start_connector_async(connector: Connector):
    """Start connector in a background thread; a failed start is recorded
    with ``_mark_start_failed``."""
    connector_uri = str(connector.uri)

    # Check if already running
    with _tasks_lock:
        if connector_uri in _running_connection_tasks:
            logger.info(f"Connection start already running for {connector_uri}")
            return
        _running_connection_tasks.add(connector_uri)

    def _start():
        try:
            logger.info(f"Starting connector {connector_uri} in background...")

            # Stop the connector first to ensure a fresh start
            try:
                connector.stop(no_update_connection_status=True)
            except Exception as e:
                logger.debug(
                    f"Could not stop connector {connector_uri} " f"before starting: {e}"
                )

            connector.start()
            logger.info(f"Connector {connector_uri} started successfully")
        except Exception as e:
            logger.error(
                f"Error starting connector {connector_uri}: {e}", exc_info=True
            )
            _mark_start_failed(connector)
        finally:
            with _tasks_lock:
                _running_connection_tasks.discard(connector_uri)
            logger.info(f"Cleaned up connection start task for {connector_uri}")

    _connection_pool.submit(_start)


def _iter_nodes_by_class(
    class_uri: str, batch_size: int = 50, kg: SINDITKGConnector | None = None
):
    """Yield all nodes of a class by paging with skip/limit, read through
    ``kg`` (default: the shared connector)."""
    kg = kg if kg is not None else sindit_kg_connector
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
    kg_connector: SINDITKGConnector | None = None,
):
    """
    Initialize all connections and properties.

    Args:
        replace: If True, replace existing connections
        batch_size: Number of nodes to fetch per batch
        async_start: If True, start connections and properties asynchronously
        username: The username to scope vault lookups
        kg_connector: The KG connector bound to the caller's workspace: the
            nodes are read through it, and the connectors and properties
            built keep it (see ``update_property_node``). Without it, the
            shared connector is used (callers not migrated yet, B2.1).
    """
    require_vault_owner(username)
    # First initialize all connections
    not_built = set()
    for node in _iter_nodes_by_class(Connection.CLASS_URI, batch_size, kg=kg_connector):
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
    # not built now: they stay attached to the connector still running
    # (decision 21). Replacing or detaching a property never deletes stored
    # data such as an S3 object (BE-17).
    for node in _iter_nodes_by_class(
        AbstractAssetProperty.CLASS_URI, batch_size, kg=kg_connector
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
    kg_connector: SINDITKGConnector | None = None,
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
    node: Connection = (
        kg_connector if kg_connector is not None else sindit_kg_connector
    ).load_node_by_uri(connection_uri)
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
    kg_connector: SINDITKGConnector | None = None,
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
    node: AbstractAssetProperty = (
        kg_connector if kg_connector is not None else sindit_kg_connector
    ).load_node_by_uri(property_uri)
    if node is not None:
        update_property_node(
            node,
            replace=replace,
            async_start=async_start,
            username=username,
            kg_connector=kg_connector,
        )
