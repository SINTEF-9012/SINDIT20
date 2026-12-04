import threading
from concurrent.futures import ThreadPoolExecutor

from sindit.knowledge_graph.graph_model import (
    AbstractAssetProperty,
    Connection,
)
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.initialize_vault import require_vault_owner, resolve_user_secret
from sindit.connectors.connector import Connector
from sindit.connectors.connector import Property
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

# Workspace graph each registered connection was built in. A failed
# replacement only stops a connection of the same workspace.
_connection_workspaces: dict[str, str | None] = {}
# Properties detached from a connection whose replacement failed, with that
# workspace: they are attached again when the connection is rebuilt there.
_detached_properties: dict[str, tuple[str | None, list]] = {}
# One lock per connection URI: registering, retiring and starting a
# connection don't interleave.
_lifecycle_locks: dict[str, threading.RLock] = {}


def _lifecycle_lock(connection_uri: str) -> threading.RLock:
    with _tasks_lock:
        return _lifecycle_locks.setdefault(connection_uri, threading.RLock())


def current_workspace_graph() -> str | None:
    """The workspace graph the shared KG connector is set to now (by the
    request that calls in). Captured once per update, before any work is
    handed to a background thread."""
    try:
        graph = sindit_kg_connector.get_graph_uri()
    except Exception:
        return None
    return str(graph) if graph else None


def kg_for_workspace(workspace: str | None):
    """A KG connector bound to ``workspace``, or the shared one without it."""
    return (
        sindit_kg_connector.for_graph(workspace) if workspace else sindit_kg_connector
    )


def _retire_connection(node_uri: str, workspace: str | None) -> None:
    """Stop and unregister the connection at ``node_uri`` after its
    replacement failed, if it belongs to ``workspace``. Its properties are
    detached and kept for the next successful rebuild in that workspace."""
    with _lifecycle_lock(node_uri):
        old = connections.get(node_uri)
        if old is None:
            return
        if _connection_workspaces.get(node_uri) != workspace:
            logger.warning(
                f"Connection {node_uri} runs for another workspace; left running"
            )
            return
        del connections[node_uri]
        _connection_workspaces.pop(node_uri, None)
        with old.observers_lock:
            observers = list((old._observers or {}).values())
            old._observers = {}
        for prop in observers:
            prop.connector = None
        _detached_properties[node_uri] = (workspace, observers)
        try:
            old.stop()
            old.cleanup()
        except Exception as e:
            logger.warning(f"Error stopping connection {node_uri}: {e}")


def _reattach_detached(node_uri: str, workspace: str | None, connector) -> None:
    """Attach the properties detached by a failed replacement in the same
    workspace, if they are still the registered ones."""
    entry = _detached_properties.pop(node_uri, None)
    if entry is None:
        return
    detached_workspace, observers = entry
    if detached_workspace != workspace:
        _detached_properties[node_uri] = entry
        return
    for prop in observers:
        if properties.get(str(prop.uri)) is prop:
            connector.attach(prop)


def update_property_node(
    node: AbstractAssetProperty,
    replace: bool = True,
    async_start: bool = False,
    username: str | None = None,
) -> Property:
    """
    Update or create a property node.

    Args:
        node: The property node to update
        replace: If True, replace existing property
        async_start: If True, start property operations asynchronously
        username: The username to scope vault lookups

    Returns:
        The property instance

    Raises:
        VaultOwnerRequired: if ``username`` (the node's owner, whose vault
            holds its connection's secrets) is missing.
    """
    require_vault_owner(username)
    if async_start:
        return _update_property_async(node, replace, username)
    else:
        return _update_property_sync(node, replace, username)


def _update_property_sync(
    node: AbstractAssetProperty, replace: bool = True, username: str | None = None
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
        new_property = create_property(node, username=username)
        if new_property is not None:
            properties[node_uri] = new_property
        return new_property
    else:
        # In case replace is False
        # Just refresh the connection
        old_property: Property = properties[node_uri]
        connection = old_property.connector
        if connection is None:
            new_property = create_property(node, username=username)
            if new_property is not None:
                properties[node_uri] = new_property
                del old_property
                return new_property

        return old_property


def _update_property_async(
    node: AbstractAssetProperty, replace: bool = True, username: str | None = None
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

            _update_property_sync(node, replace, username)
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
                property.connector = None
        finally:
            connection.observers_lock.release()

        connection.stop()
        connection.cleanup()
        del connections[node_uri]
        _connection_workspaces.pop(node_uri, None)
        _detached_properties.pop(node_uri, None)
        return True
    _detached_properties.pop(node_uri, None)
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
    node: AbstractAssetProperty, username: str | None = None
) -> Property:
    new_property = None
    if node is not None:
        node_uri = str(node.uri)
        connection_node = node.propertyConnection
        if connection_node is not None:
            connection_uri = str(connection_node.uri)

            if isinstance(connection_node, URIRefNode):
                connection_node: Connection = sindit_kg_connector.load_node_by_uri(
                    connection_uri
                )

            if connection_node is not None:
                if connection_uri not in connections:
                    connection = update_connection_node(
                        connection_node, username=username
                    )
                else:
                    connection = connections[connection_uri]
                if connection is not None:
                    new_property = property_factory.create(
                        key=str(connection_node.type).lower(),
                        uri=node_uri,
                        kg_connector=sindit_kg_connector,
                        node=node,
                    )
                    if new_property is not None:
                        # A property reattached after a failed replacement
                        # is replaced by the new one.
                        stale = (connection._observers or {}).get(node_uri)
                        if stale is not None and stale is not new_property:
                            connection.detach(stale)
                        connection.attach(new_property)

    return new_property


# TODO: Add support for other types of connections here
def create_connector(node: Connection, username: str | None = None) -> Connector:
    password = None
    token = None
    connector: Connector = None
    node_uri = None

    if node is not None:
        node_uri = str(node.uri)
        # Only the owner's vault, never the global one (BE-06). A path that is
        # set but not in that vault raises UnresolvedSecret, so the connector
        # is not created and does not connect without its secret.
        password = resolve_user_secret(username, node.passwordPath)
        token = resolve_user_secret(username, node.tokenPath)

        connector = connector_factory.create(
            key=str(node.type).lower(),
            host=node.host,
            port=node.port,
            username=node.username,
            password=password,
            uri=node_uri,
            kg_connector=sindit_kg_connector,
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
) -> Connector:
    """
    Update or create a connection node.

    Args:
        node: The connection node to update
        replace: If True, stop and replace existing connection
        async_start: If True, start the connector in a background thread

    Returns:
        The connector instance (may not be started yet if async_start=True),
        or None if it could not be created (for example, a secret path that is
        not in the owner's vault)

    Raises:
        VaultOwnerRequired: if ``username`` (the node's owner, whose vault
            holds its secrets) is missing.
    """
    require_vault_owner(username)
    workspace = current_workspace_graph()
    try:
        node_uri = str(node.uri)

        # If the connection already exists and replace is False,
        # return the connection
        if node_uri in connections and not replace:
            connector: Connector = connections[node_uri]
            if connector is not None and not connector.is_connected:
                if async_start:
                    _start_connector_async(connector, node)
                else:
                    _start_connector_sync(connector, node)
            return connector

        connector = create_connector(node, username=username)
        if connector is not None:
            with _lifecycle_lock(node_uri):
                if node_uri in connections:
                    old_connector = connections[node_uri]

                    try:
                        old_connector.stop()
                    except Exception:
                        pass

                    replace_connector(connector, old_connector)
                    del old_connector

                connections[node_uri] = connector
                _connection_workspaces[node_uri] = workspace
                _reattach_detached(node_uri, workspace, connector)

            if async_start:
                _start_connector_async(connector, node)
            else:
                _start_connector_sync(connector, node)

            return connector
    except Exception as e:
        logger.error(f"Error updating connection node {node.uri}: {e}")

        # A failed replacement (for example, a secret path that is not in the
        # owner's vault) must not leave the old connector of this workspace
        # running with its previous secret while the graph says disconnected.
        if replace and node is not None:
            _retire_connection(str(node.uri), workspace)

        # Change the isConnected property to False, in the caller's workspace
        if node is not None:
            node.isConnected = False
            try:
                kg_for_workspace(workspace).save_node(node)
            except Exception as save_error:
                logger.error(
                    f"Could not save the status of connection {node.uri}: "
                    f"{save_error}"
                )

    return None


def _start_connector_sync(connector: Connector, node: Connection):
    """Start connector synchronously, unless it was replaced or retired."""
    try:
        with _lifecycle_lock(str(connector.uri)):
            if connections.get(str(connector.uri)) is not connector:
                logger.info(f"Connection {connector.uri} was replaced; not started")
                return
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
        node.isConnected = False
        sindit_kg_connector.save_node(node)


def _start_connector_async(connector: Connector, node: Connection):
    """Start connector in a background thread."""
    connector_uri = str(connector.uri)

    # Check if already running
    with _tasks_lock:
        if connector_uri in _running_connection_tasks:
            logger.info(f"Connection start already running for {connector_uri}")
            return
        _running_connection_tasks.add(connector_uri)

    def _start():
        try:
            # Start what is registered when the task runs, under the lock that
            # replacing and retiring take: a connector replaced or retired
            # while this task waited is not started.
            with _lifecycle_lock(connector_uri):
                current = connections.get(connector_uri)
                if current is None:
                    logger.info(f"Connection {connector_uri} was removed; not started")
                    return
                logger.info(f"Starting connector {connector_uri} in background...")

                # Stop the connector first to ensure a fresh start
                try:
                    current.stop(no_update_connection_status=True)
                except Exception as e:
                    logger.debug(
                        f"Could not stop connector {connector_uri} "
                        f"before starting: {e}"
                    )

                current.start()
            logger.info(f"Connector {connector_uri} started successfully")
        except Exception as e:
            logger.error(
                f"Error starting connector {connector_uri}: {e}", exc_info=True
            )
            try:
                node.isConnected = False
                sindit_kg_connector.save_node(node)
            except Exception:
                pass
        finally:
            with _tasks_lock:
                _running_connection_tasks.discard(connector_uri)
            logger.info(f"Cleaned up connection start task for {connector_uri}")

    _connection_pool.submit(_start)


def _iter_nodes_by_class(class_uri: str, batch_size: int = 50):
    """Yield all nodes of a class by paging with skip/limit."""
    skip = 0
    seen = set()
    while True:
        batch = sindit_kg_connector.load_nodes_by_class(
            class_uri, skip=skip, limit=batch_size
        )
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
):
    """
    Initialize all connections and properties.

    Args:
        replace: If True, replace existing connections
        batch_size: Number of nodes to fetch per batch
        async_start: If True, start connections and properties asynchronously
        username: The username to scope vault lookups
    """
    # First initialize all connections
    for node in _iter_nodes_by_class(Connection.CLASS_URI, batch_size):
        update_connection_node(
            node, replace=replace, async_start=async_start, username=username
        )

    # Then initialize all properties
    for node in _iter_nodes_by_class(AbstractAssetProperty.CLASS_URI, batch_size):
        update_property_node(
            node, replace=replace, async_start=async_start, username=username
        )


def refresh_connection(
    connection_uri: str,
    replace: bool = True,
    async_start: bool = False,
    username: str | None = None,
):
    """
    Refresh a specific connection by its URI.

    Args:
        connection_uri: The URI of the connection to refresh
        replace: If True, replace existing connection
        async_start: If True, start the connection asynchronously
        username: The username to scope vault lookups
    """
    node: Connection = sindit_kg_connector.load_node_by_uri(connection_uri)
    if node is not None:
        update_connection_node(
            node, replace=replace, async_start=async_start, username=username
        )


def refresh_property(
    property_uri: str,
    replace: bool = True,
    async_start: bool = False,
    username: str | None = None,
):
    """
    Refresh a specific property by its URI.

    Args:
        property_uri: The URI of the property to refresh
        replace: If True, replace existing property
        async_start: If True, start the property asynchronously
        username: The username to scope vault lookups
    """
    node: AbstractAssetProperty = sindit_kg_connector.load_node_by_uri(property_uri)
    if node is not None:
        update_property_node(
            node, replace=replace, async_start=async_start, username=username
        )
