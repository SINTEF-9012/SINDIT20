# from abc import ABC, abstractmethod
import re
import threading
import psycopg2
from sindit.connectors.connector import Connector
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util import outbound
from sindit.util.log import LogSafe, log_error, logger, node_ref
from sindit.connectors.connector_factory import ObjectBuilder, connector_factory


class UnusableQuery(LogSafe, ValueError):
    """A property's query cannot be run as it is. The text says why and
    quotes nothing of the query, so it is logged (BE-31)."""


# The first word of a query that only reads.
_READ_KEYWORDS = ("SELECT", "WITH", "VALUES", "TABLE")


def _placeholders(text: str) -> int:
    """The number of psycopg2 ``%s`` placeholders in ``text`` (``%%`` is a
    literal ``%``)."""
    count, i = 0, 0
    while i < len(text):
        if text[i] == "%":
            count += text[i + 1 : i + 2] == "s"
            i += 2
        else:
            i += 1
    return count


def check_read_query(query_str: str, placeholders: int | None = None) -> str:
    """Return ``query_str`` if it is one statement that starts as a read
    query, else raise ValueError. With ``placeholders``, the query is a
    template for psycopg2 that must have exactly that many ``%s``, each
    outside literals, quoted identifiers and comments: psycopg2 fills them
    in everywhere, and a value put into a comment could end it.

    PostgreSQL runs every statement of a query string sent by psycopg2, so a
    second statement could end the read-only transaction the query runs in.
    The text outside string literals, quoted identifiers and comments may
    hold no ``;`` other than at the end. To lex as PostgreSQL does with
    ``standard_conforming_strings`` on (required), backslashes
    are refused outside comments and quoted identifiers (in an ``E''``
    literal they would escape a quote), and so is ``$`` outside literals,
    identifiers and comments (dollar quoting).
    """
    if not isinstance(query_str, str) or not query_str.strip():
        raise UnusableQuery("The query is empty")
    text = query_str
    code = []  # the text outside literals, identifiers and comments
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in "'\"":
            # A string literal ('...') or quoted identifier ("..."); a
            # doubled quote stands for one.
            j = i + 1
            while True:
                if j >= n:
                    raise UnusableQuery("The query has an unterminated quote")
                if c == "'" and text[j] == "\\":
                    raise UnusableQuery("The query may not contain backslashes")
                if text[j] == c:
                    if j + 1 < n and text[j + 1] == c:
                        j += 2
                        continue
                    break
                j += 1
            code.append(" ")
            i = j + 1
        elif text.startswith("--", i):
            j = i
            while j < n and text[j] not in "\r\n":
                j += 1
            code.append(" ")
            i = j
        elif text.startswith("/*", i):
            depth, j = 1, i + 2
            while depth:
                if j >= n:
                    raise UnusableQuery("The query has an unterminated comment")
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            code.append(" ")
            i = j
        elif c == "\\":
            raise UnusableQuery("The query may not contain backslashes")
        elif c == "$":
            raise UnusableQuery("The query may not contain $ outside quotes")
        else:
            code.append(c)
            i += 1
    code_text = "".join(code)
    if placeholders is not None and not (
        _placeholders(code_text) == _placeholders(text) == placeholders
    ):
        raise UnusableQuery("The query has a parameter inside a literal or comment")
    statements = code_text.strip().rstrip(";").strip()
    if ";" in statements:
        raise UnusableQuery("The query may hold one statement only")
    first = re.match(r"[\s(]*([A-Za-z]+)", statements)
    if first is None or first.group(1).upper() not in _READ_KEYWORDS:
        raise UnusableQuery(
            "The query must be a read query (SELECT, WITH, VALUES or TABLE)"
        )
    return query_str


# A table or column name as PostgreSQL's scanner reads it unquoted (any
# character beyond ASCII counts as a letter), or double-quoted (a doubled
# quote stands for one), with PostgreSQL's whitespace around it.
_SPACE = r"[ \t\n\r\f\v]*"
_NAME_PART = re.compile(
    _SPACE
    + r"(?:([A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_$\u0080-\U0010ffff]*)"
    + r'|"((?:[^"]|"")+)")'
    + _SPACE
)


def _fold(name: str) -> str:
    """``name`` with ASCII letters in lower case, as PostgreSQL folds an
    unquoted name in a UTF-8 database."""
    return "".join(c.lower() if c.isascii() else c for c in name)


def quote_name(name: str, what: str = "name") -> str:
    """``name``, a table or column name with optional qualifiers
    (``schema.table``, ``t.id``), as quoted SQL identifiers (BE-37). Each
    part is either a plain name, folded as PostgreSQL folds unquoted names,
    or a double-quoted name, kept as written. Anything else (an expression,
    ``*``, a second statement, a NUL character) raises ValueError, naming
    ``what`` but not the name, which is the node's data. A ``%`` in a name
    is kept: callers binding parameters double it.
    """
    refused = ValueError(f"the {what} is not a table or column name")
    if not isinstance(name, str):
        raise refused
    parts, i = [], 0
    while True:
        match = _NAME_PART.match(name, i)
        if match is None:
            raise refused
        plain, quoted = match.groups()
        part = _fold(plain) if plain is not None else quoted.replace('""', '"')
        if "\0" in part:
            raise refused
        parts.append('"' + part.replace('"', '""') + '"')
        i = match.end()
        if i == len(name):
            return ".".join(parts)
        if name[i] != ".":
            raise refused
        i += 1


def select_query(
    table: str,
    field: str | list,
    conditions: dict | None,
    order_by: str | None = None,
) -> str:
    """The SELECT a property with ``table``, ``field`` (one name or a list)
    and ``conditions`` (column name to value) runs, with every name quoted
    (``quote_name``) and a ``%s`` for each condition value, which is bound
    as a parameter (as text). It reads one row: with ``order_by`` (a column
    name), the one with the largest value in that column (BE-50, decision
    27), else any. With conditions, a ``%`` in a name is doubled for
    psycopg2; without, the query is sent without parameters, as is.
    Raises ValueError for unusable names, without the names."""
    fields = field if isinstance(field, list) else [field]
    if not fields:
        raise ValueError("there is no field to read")
    if conditions is not None and not isinstance(conditions, dict):
        raise ValueError("the conditions must map column names to values")
    names = [quote_name(f, "field") for f in fields]
    names.append(quote_name(table, "table"))
    keys = [quote_name(key, "condition name") for key in conditions or {}]
    order = None if order_by is None else quote_name(order_by, "orderBy column")
    if keys:
        names = [name.replace("%", "%%") for name in names]
        keys = [key.replace("%", "%%") for key in keys]
        if order is not None:
            order = order.replace("%", "%%")
    query = f"SELECT {', '.join(names[:-1])} FROM {names[-1]}"
    if keys:
        query += " WHERE " + " AND ".join(f"{key}=%s" for key in keys)
    if order is not None:
        # Rows without a value in the column come last.
        query += f" ORDER BY {order} DESC NULLS LAST"
    query += " LIMIT 1"
    return check_read_query(query, len(keys) if keys else None)


class PostgreSQLConnector(Connector):
    """PostgreSQL connector class.

    This class provides methods to connect to and interact with a
    PostgreSQL database. It supports querying data from the database
    and notifying attached properties of any changes.

    Args:
        host (str): The hostname or IP address of the PostgreSQL server.
        port (int): The port number of the PostgreSQL server.
        dbname (str): The name of the PostgreSQL database.
        user (str): The username for accessing the PostgreSQL database.
        password (str, optional): The password for accessing the database.
            Defaults to None.
    """

    id: str = "postgresql"

    def __init__(
        self,
        host: str = "localhost",
        port: int = 5432,
        dbname: str = None,
        user: str = None,
        password: str = None,
        uri: str = None,
        kg_connector: SINDITKGConnector = None,
        update_interval: int = 30,  # update every 30 seconds
        connect_timeout: int = 10,
        reconnect_delay: float = 5,
        max_reconnect_delay: float = 300,
        stop_timeout: float = 5,
    ):
        super().__init__()

        self.host = host
        self.port = str(port)
        self.dbname = dbname
        self.user = user
        self.password = password
        self.connection = None

        self.uri = f"postgresql://{host}:{port}/{dbname}"
        if uri is not None:
            self.uri = uri

        self.kg_connector = kg_connector

        self.thread = None
        self._stop_event = threading.Event()
        self.update_interval = update_interval
        # Seconds: to connect; between the first failed attempt to connect
        # and the next, doubled after each failed one up to the maximum;
        # that ``stop`` waits for the polling thread.
        self.connect_timeout = connect_timeout
        self.reconnect_delay = reconnect_delay
        self.max_reconnect_delay = max_reconnect_delay
        self.stop_timeout = stop_timeout
        # Held while ``connection`` is replaced (never during I/O).
        self._connection_lock = threading.Lock()
        # The status last stored by this connector (None: not known).
        self._stored_status = None

    def check_destination(self) -> None:
        outbound.check_host(self.host, self.port)

    def _connect(self):
        """A new connection to the server (``connect_timeout`` seconds at
        most per address), in autocommit mode: ``read`` opens its own
        transactions. Made to an allowed address of the host, looked up
        once (``hostaddr``); ``host`` still names the server for TLS
        (BE-69)."""

        def connect(address, port):
            return psycopg2.connect(
                host=self.host,
                hostaddr=address,
                port=port,
                dbname=self.dbname,
                user=self.user,
                password=self.password,
                connect_timeout=self.connect_timeout,
            )

        connection = outbound.open_connection(
            self.host, self.port, connect, errors=(psycopg2.OperationalError,)
        )
        connection.autocommit = True
        return connection

    def start(self, **kwargs):
        """Connect to the PostgreSQL server and start polling. If the server
        cannot be reached, the connection is stored as not connected (only
        its status) and the polling thread keeps trying (BE-51); a
        destination the policy refuses raises ``DestinationRefused`` (BE-69).
        Does nothing while the connector runs (until ``stop``)."""
        if self._running():
            return
        self.check_destination()
        stop_event = threading.Event()
        self._stored_status = None
        connection = self._try_connect("could not connect")
        if connection is not None:
            logger.info(
                f"Connector {node_ref(self.uri)} successfully connected to PostgreSQL"
            )
        with self._connection_lock:
            self.connection = connection
        self._report(stop_event, connection is not None)
        # Each polling thread has its own stop event and connection: one
        # still ending after ``stop`` neither polls on nor reports.
        self._stop_event = stop_event
        self.thread = threading.Thread(
            target=self.update_property, args=(stop_event, connection)
        )
        self.thread.daemon = True
        self.thread.start()

    def _running(self) -> bool:
        thread = self.thread
        return (
            thread is not None and thread.is_alive() and not self._stop_event.is_set()
        )

    def stop(self, **kwargs):
        """Stop polling and disconnect from the PostgreSQL server. Waits at
        most ``stop_timeout`` seconds for the polling thread; a thread still
        reading closes its connection itself when it ends, so ``stop`` never
        waits for the database (BE-52). Works when the connector never
        started (BE-53)."""
        self._stop_event.set()
        thread, self.thread = self.thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(self.stop_timeout)
        with self._connection_lock:
            connection, self.connection = self.connection, None
        if thread is None:
            # No polling thread owns it.
            self._close(connection)
        self._stored_status = None
        if not kwargs.get("no_update_connection_status"):
            self.update_connection_status(False)

        logger.info(f"Connector {node_ref(self.uri)} disconnected from PostgreSQL")

    def query(self, query_str, params=None):
        """Execute a read query on the PostgreSQL database (``read``).

        Args:
            query_str (str): The SQL query to execute.
            params (list, optional): Values bound to its ``%s`` placeholders.

        Returns:
            list: Query result as a list of rows.

        """
        return self.read(query_str, params)[1]

    def query_first_row(self, query_str):
        """Run a property's own SQL query (X-02) and fetch its first row
        (``read``).

        Returns:
            tuple: The column names and the first row (None without rows).
        """
        columns, rows = self.read(query_str, limit=1)
        # The column names become the keys of the property's value.
        if len(set(columns)) != len(columns):
            raise UnusableQuery(
                "The query returns several columns with the same name; "
                "give them distinct names with AS"
            )
        return columns, (rows[0] if rows else None)

    def read(self, query_str, params=None, limit: int | None = None):
        """Run one read query and fetch its rows (``limit``: at most that
        many). ``params`` are bound to its ``%s`` placeholders by psycopg2.

        The query (before ``params`` are bound) must pass
        ``check_read_query``, and the session must have
        ``standard_conforming_strings`` on (PostgreSQL's default), as the
        check and psycopg2's quoting of ``params`` assume. It runs in a
        read-only transaction that is rolled back, and the session is reset afterwards
        (``DISCARD ALL``), whatever the query did: settings, session locks
        or temporary state do not reach the next query. The database
        account's grants still decide what the query may read and call.

        Returns:
            tuple: The column names and the rows.

        Raises:
            ValueError: if the query is not a single read query or returns
                no result set.
        """
        connection = self.connection
        if not connection:
            raise ConnectionError("PostgreSQL connection is not active.")
        check_read_query(query_str, None if params is None else len(params))
        if connection.get_parameter_status("standard_conforming_strings") != "on":
            raise UnusableQuery("standard_conforming_strings is off on the server")

        try:
            with connection.cursor() as cursor:
                cursor.execute("BEGIN READ ONLY")
                cursor.execute(query_str, params)
                if cursor.description is None:
                    raise UnusableQuery("The query returns no rows: not a read query")
                columns = [column[0] for column in cursor.description]
                if limit is None:
                    rows = cursor.fetchall()
                else:
                    rows = cursor.fetchmany(limit)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("ROLLBACK")
                cursor.execute("DISCARD ALL")
        return columns, rows

    def _try_connect(self, failure: str):
        """A new connection, or None if the server cannot be reached (logged
        with the kind of error only: the driver's message can name the
        database account and hosts). A destination the outbound policy
        refuses (its name resolves elsewhere now) is no outage to retry: it
        raises ``DestinationRefused`` (BE-69)."""
        try:
            return self._connect()
        except outbound.DestinationRefused:
            raise
        except Exception as e:
            logger.error(
                f"Connector {node_ref(self.uri)} {failure} to PostgreSQL "
                f"({type(e).__name__})"
            )
            return None

    def _close(self, connection) -> None:
        if connection is None:
            return
        try:
            connection.close()
        except Exception as e:
            logger.debug(
                f"Connector {node_ref(self.uri)} could not close a connection "
                f"({type(e).__name__})"
            )

    def _usable(self, connection) -> bool:
        """Whether ``connection`` is open and the server answers a query."""
        if connection.closed:
            return False
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
        except Exception as e:
            logger.debug(
                "Connector %s connection check failed (%s)",
                node_ref(self.uri),
                type(e).__name__,
            )
            return False
        return not connection.closed

    def _publish(self, stop_event: threading.Event, connection) -> None:
        """Make ``connection`` the one properties read through, unless the
        polling thread of ``stop_event`` has been stopped."""
        with self._connection_lock:
            if not stop_event.is_set():
                self.connection = connection

    def _report(self, stop_event: threading.Event, is_connected: bool) -> None:
        """Store the connection's status (only ``isConnected``) if it changed
        since it was last stored, unless the polling thread of
        ``stop_event`` has been stopped or the connector retired. A failed
        write is logged and tried again on the next call."""
        with self.status_lock:
            if stop_event.is_set() or self.retired:
                return
            self.is_connected = is_connected
            if self.kg_connector is None or self._stored_status is is_connected:
                return
            try:
                self.kg_connector.set_connection_status(self.uri, is_connected)
            except Exception as e:
                logger.error(
                    f"Connector {node_ref(self.uri)} could not store its status "
                    f"({type(e).__name__}); tried again on the next poll"
                )
                return
            self._stored_status = is_connected

    def update_property(self, stop_event: threading.Event = None, connection=None):
        """Poll the attached properties every ``update_interval`` seconds
        until ``stop_event`` is set. A lost connection is stored as not
        connected, and a new one is tried at once and then after
        ``reconnect_delay`` seconds, doubled after each failed attempt up to
        ``max_reconnect_delay`` (BE-51). The thread owns ``connection`` and
        the ones it makes, and closes the last when it ends."""
        if stop_event is None:
            stop_event = self._stop_event
        delay = self.reconnect_delay
        # Without a connection, the start has just tried to connect.
        tried = connection is None
        try:
            while not stop_event.is_set():
                if connection is not None and not self._usable(connection):
                    logger.warning(
                        f"Connector {node_ref(self.uri)} lost its PostgreSQL connection"
                    )
                    self._publish(stop_event, None)
                    self._close(connection)
                    connection = None
                    self._report(stop_event, False)
                if connection is None and not tried:
                    try:
                        connection = self._try_connect("could not reconnect")
                    except outbound.DestinationRefused as e:
                        # Polling ends; a refresh or save builds it again.
                        log_error("Connector %s stopped polling", e, node_ref(self.uri))
                        self._report(stop_event, False)
                        break
                    if connection is not None:
                        logger.info(
                            f"Connector {node_ref(self.uri)} reconnected to PostgreSQL"
                        )
                        self._publish(stop_event, connection)
                tried = False
                self._report(stop_event, connection is not None)
                if connection is None:
                    wait = delay
                    delay = min(delay * 2, self.max_reconnect_delay)
                else:
                    if stop_event.is_set():
                        # Stopped while it checked or connected: a new
                        # thread may poll already.
                        break
                    delay = self.reconnect_delay
                    wait = self.update_interval
                    try:
                        logger.debug(
                            f"PostgreSQL node {node_ref(self.uri)} updating property"
                        )
                        self.notify()
                    except Exception as e:
                        log_error(
                            "PostgreSQL connector %s: error updating its properties",
                            e,
                            node_ref(self.uri),
                        )
                stop_event.wait(wait)
        finally:
            with self._connection_lock:
                if connection is not None and self.connection is connection:
                    self.connection = None
            self._close(connection)


class PostgreSQLConnectorBuilder(ObjectBuilder):
    def build(
        self, host, port, username, password, uri, kg_connector, configuration, **kwargs
    ):
        dbname = None
        if configuration is not None:
            if "dbname" in configuration:
                dbname = configuration.get("dbname")
        if dbname is None:
            raise ValueError("PostgreSQL database name is required.")

        connector = PostgreSQLConnector(
            host=host,
            port=port,
            dbname=dbname,
            user=username,
            password=password,
            uri=uri,
            kg_connector=kg_connector,
        )
        return connector


connector_factory.register_builder(PostgreSQLConnector.id, PostgreSQLConnectorBuilder())
