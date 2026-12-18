"""Database properties created from the canvas work (B3.7a), and their
polling (B3.7c).

- X-02: a PostgreSQL ``DatabaseProperty`` with only a ``query`` (what the
  canvas sends, no ``propertyIdentifiers``) is built and polled;
- BE-48: an InfluxDB ``TimeseriesProperty`` with some of its four selectors
  left out is built;
- BE-49: a property update failing in the background is logged at ERROR;
- BE-37 (B3.7b): selector names and values cannot change the SQL or Flux
  query they are placed in;
- BE-50 to BE-53 (B3.7c): one row is read, a lost PostgreSQL connection is
  reconnected and reported, polling stops at once, and stop() works on a
  connector that never started.

No database: psycopg2's ``connect`` and the InfluxDB client are fakes. The
route tests reuse the in-memory API of test_workspace_isolation.py.
"""

import logging
import re
import threading
import time
import types

import pandas as pd
import psycopg2
import pytest

import sindit.connectors.connector_influxdb as connector_influxdb
import sindit.connectors.connector_postgresql as connector_postgresql
import tests.test_workspace_isolation as isolation
from sindit.connectors.connector_factory import connector_factory, property_factory
from sindit.connectors.connector_influxdb import InfluxDBConnector
from sindit.connectors.connector_postgresql import (
    PostgreSQLConnector,
    check_read_query,
)
from sindit.connectors.property_influxdb import InfluxDBProperty
from sindit.connectors.property_postgresql import PostgreSQLProperty
from sindit.knowledge_graph.graph_model import DatabaseProperty, TimeseriesProperty
from sindit.util.log import node_ref

# The in-memory API of test_workspace_isolation.py (module-scoped there too).
api = isolation.api
fresh = isolation.fresh
_auth, _key, _node = isolation._auth, isolation._key, isolation._node

EX = "http://example.org/b3-7a#"
CONNECTION = EX + "postgresql-connection"
PROPERTY = EX + "temperature"
QUERY = "SELECT temperature FROM readings ORDER BY ts DESC LIMIT 1"
# What the connector sends before and after a query.
BEFORE = ["BEGIN READ ONLY"]
AFTER = ["ROLLBACK", "DISCARD ALL"]
CONTROL = (*BEFORE, *AFTER)


class FakeCursor:
    """A psycopg2 cursor: the database's query answers with its columns and
    rows (``columns`` None: no result set, as a command); control statements
    answer nothing."""

    def __init__(self, db):
        self.db = db
        self.description = None

    def execute(self, query, params=None):
        self.db.executed.append(query if params is None else (query, params))
        if query in CONTROL or self.db.columns is None:
            self.description = None
            return
        if self.db.failure is not None:
            raise self.db.failure
        self.description = [(name,) for name in self.db.columns]
        self._rows = list(self.db.rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def fetchmany(self, size):
        return self._rows[:size]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeDatabase:
    """Stands in for a psycopg2 connection."""

    def __init__(self, columns=("temperature",), rows=((21.5,),), failure=None):
        self.columns = columns
        self.rows = rows
        self.failure = failure
        self.executed = []
        self.standard_conforming_strings = "on"
        # As psycopg2's: 0 while open, nonzero once closed or lost.
        self.closed = 0

    def get_parameter_status(self, name):
        assert name == "standard_conforming_strings"
        return self.standard_conforming_strings

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = 1

    def drop(self):
        """The server goes away: every statement fails, and psycopg2 marks
        the connection as closed."""
        self.closed = 2
        self.failure = psycopg2.OperationalError("server closed the connection")


def _database_property(**fields):
    return DatabaseProperty(
        uri=PROPERTY,
        label="Temperature",
        propertyConnection={"uri": CONNECTION},
        **fields,
    )


def _build(kind, node):
    return property_factory.create(key=kind, uri=node.uri, kg_connector=None, node=node)


def _polled(prop, connector):
    connector.attach(prop)
    connector.notify()
    return prop.value


def _postgresql(db):
    connector = PostgreSQLConnector(dbname="factory")
    connector.connection = db
    return connector


# X-02


@pytest.fixture
def database(fresh, monkeypatch):
    """psycopg2 connects to a fake database; the connector's polling thread
    does nothing (the tests poll with ``notify``)."""
    db = FakeDatabase()
    monkeypatch.setattr(connector_postgresql.psycopg2, "connect", lambda **kwargs: db)
    monkeypatch.setattr(
        PostgreSQLConnector, "update_property", lambda self, *args: None
    )
    return types.SimpleNamespace(api=fresh, db=db)


def _post_connection(api):
    response = api.client.post(
        "/kg/connection",
        json={
            "uri": CONNECTION,
            "type": "postgresql",
            "host": "db.invalid",
            "port": 5432,
            "configuration": {"dbname": "factory"},
        },
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200, response.text
    return api.connectors.connections[_key(api, "alice", CONNECTION)]


def _post_query_property(api):
    """The canvas's payload: a query and no propertyIdentifiers."""
    response = api.client.post(
        "/kg/database_property",
        json={
            "uri": PROPERTY,
            "label": "Temperature",
            "propertyConnection": {"uri": CONNECTION},
            "query": QUERY,
        },
        headers=_auth(api, "alice"),
    )
    assert response.status_code == 200, response.text


def test_a_postgresql_property_with_only_a_query_is_created_and_polled(database):
    api, db = database.api, database.db
    connector = _post_connection(api)

    _post_query_property(api)

    prop = api.connectors.properties.get(_key(api, "alice", PROPERTY))
    assert isinstance(prop, PostgreSQLProperty)
    assert prop.connector is connector
    connector.notify()
    assert db.executed == [*BEFORE, QUERY, *AFTER]
    assert float(_node(api, "alice", PROPERTY).propertyValue) == 21.5


def test_a_query_with_several_columns_stores_each_value(database):
    api, db = database.api, database.db
    db.columns, db.rows = ("temperature", "humidity"), ((21.5, 40), (19.0, 45))
    connector = _post_connection(api)
    _post_query_property(api)

    connector.notify()

    stored = _node(api, "alice", PROPERTY).propertyValue
    assert {key: float(value) for key, value in stored.items()} == {
        "temperature": 21.5,
        "humidity": 40.0,
    }


def test_a_query_without_rows_leaves_the_value():
    prop = _build("postgresql", _database_property(query=QUERY))

    assert _polled(prop, _postgresql(FakeDatabase(rows=()))) is None


@pytest.mark.parametrize(
    "db, message",
    [
        (FakeDatabase(columns=None), "not a read query"),
        (FakeDatabase(columns=("id", "id"), rows=((1, 2),)), "same name"),
        # A database error's text can quote the query or a value (B4.2,
        # BE-31): only its type is logged.
        (FakeDatabase(failure=RuntimeError("syntax error")), "RuntimeError"),
    ],
)
def test_a_refused_or_failing_query_resets_the_session(db, message, caplog):
    """No value, the reason logged at ERROR, and the session reset for the
    next property's query."""
    prop = _build("postgresql", _database_property(query=QUERY))

    with caplog.at_level(logging.ERROR, logger="sindit"):
        value = _polled(prop, _postgresql(db))

    assert value is None
    assert message in caplog.text
    assert "syntax error" not in caplog.text
    assert db.executed[:1] == BEFORE
    assert db.executed[-2:] == AFTER


def test_identifiers_win_over_a_query():
    """A node that has table and field reads them, as before B3.7a, also if it
    has a query."""
    db = FakeDatabase()
    prop = _build(
        "postgresql",
        _database_property(
            query=QUERY, propertyIdentifiers={"table": "t", "field": "f"}
        ),
    )

    assert prop.query is None
    assert _polled(prop, _postgresql(db)) == 21.5
    assert db.executed == [*BEFORE, 'SELECT "f" FROM "t" LIMIT 1', *AFTER]


@pytest.mark.parametrize(
    "query",
    [
        QUERY,
        QUERY + " ;  ",
        "-- latest\nSELECT 'a;b' AS \"x;y\" /* ; /* nested */ ; */ FROM t;",
        "SELECT 'it''s $5' FROM t",
        "WITH r AS (SELECT * FROM t) SELECT max(v) FROM r",
        "(SELECT 1)",
        "select*from t",
    ],
)
def test_one_read_query_is_accepted(query):
    assert check_read_query(query) == query


@pytest.mark.parametrize(
    "query, message",
    [
        ("SELECT 1; DELETE FROM t", "one statement"),
        ("COMMIT; SELECT 1", "one statement"),
        ("COMMIT", "read query"),
        ("SELECT 1 -- x\n; SET search_path = x", "one statement"),
        ("SELECT 'a' /* ; */; DROP TABLE t", "one statement"),
        ("SELECT E'\\''; DELETE FROM t; --'", "backslash"),
        ("SELECT 'a\\'; DELETE FROM t", "backslash"),
        ("SELECT $x$; DELETE FROM t; $x$", "$"),
        ("SELECT foo$bar FROM t", "$"),
        ("SELECT 'a", "unterminated"),
        ("SELECT 1 /* /* */ ; DELETE FROM t", "unterminated"),
        ("DELETE FROM t", "read query"),
        ("  ", "empty"),
    ],
)
def test_other_queries_are_refused(query, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        check_read_query(query)


def test_a_property_with_several_statements_is_not_built_and_logged(caplog):
    with caplog.at_level(logging.ERROR, logger="sindit"):
        prop = _build(
            "postgresql", _database_property(query="SELECT 1; COMMIT; DELETE FROM t")
        )

    assert prop is None
    assert node_ref(PROPERTY) in caplog.text and "one statement" in caplog.text


# BE-37


def _identifiers(**identifiers):
    return _database_property(
        propertyIdentifiers={"table": "t", "field": "f", **identifiers}
    )


@pytest.mark.parametrize(
    "identifiers",
    [
        {"conditions": {"k=k; COMMIT; DELETE FROM t WHERE k": "x"}},
        # A name that would put the value's placeholder into a comment, a
        # literal or a quoted identifier (B3.7a round 4, finding 11).
        {"conditions": {"k --": "\n; DELETE FROM t; --"}},
        {"conditions": {"k /*": "x"}},
        {"conditions": {"k = 'x' AND k ='": "x"}},
        {"conditions": {'k = "': "x"}},
        {"conditions": "k = 1; DELETE FROM t"},
        {"table": "t; DELETE FROM t"},
        {"table": 't" ; DELETE FROM "t'},
        {"table": "t WHERE false UNION SELECT secret FROM s"},
        {"field": "f FROM t; DELETE FROM t; SELECT f"},
        {"field": ["f", "pg_sleep(10)"]},
        {"field": "*"},
        {"field": []},
        {"field": '"f\x00"'},
        {"table": ""},
        {"orderBy": "ts DESC; DELETE FROM t"},
        {"orderBy": ["ts"]},
    ],
)
def test_names_that_are_not_names_are_not_built(identifiers, caplog):
    """A table, field or condition name is a (qualified) name, nothing else:
    an expression, a second statement or a placeholder in it is refused when
    the property is built, and nothing runs."""
    with caplog.at_level(logging.ERROR, logger="sindit"):
        prop = _build("postgresql", _identifiers(**identifiers))

    assert prop is None
    assert node_ref(PROPERTY) in caplog.text and "unusable identifiers" in caplog.text


def test_a_refused_name_is_not_logged(caplog):
    """A refused name is the node's data and may hold anything: the log says
    which selector was refused, not what it holds (round 1, finding 1)."""
    marker = "personal-4711"
    for identifiers in (
        {"table": f"{marker}; x"},
        {"field": f"{marker} x"},
        {"conditions": {f"{marker} = 1 OR k": "x"}},
        {"orderBy": f"{marker} x"},
    ):
        with caplog.at_level(logging.ERROR, logger="sindit"):
            assert _build("postgresql", _identifiers(**identifiers)) is None

    assert marker not in caplog.text
    for what in ("table", "field", "condition name", "orderBy column"):
        assert f"the {what} is not a table or column name" in caplog.text


@pytest.mark.parametrize(
    "identifiers, columns, executed, value",
    [
        # Unquoted names fold ASCII letters to lower case, as PostgreSQL
        # reads them in a UTF-8 database; other letters are kept.
        (
            {"table": "Readings", "field": "TempÉrature"},
            ("tempÉrature",),
            'SELECT "tempÉrature" FROM "readings" LIMIT 1',
            21.5,
        ),
        (
            {"table": "plant.readings", "field": ["readings.ts", "readings.v"]},
            ("ts", "v"),
            'SELECT "readings"."ts", "readings"."v" FROM "plant"."readings" LIMIT 1',
            {"readings.ts": 21.5, "readings.v": 22.5},
        ),
        # A quoted name is kept as written, a doubled quote stands for one.
        (
            {"table": '"My ""Table"""', "field": '"Temp °C"'},
            ("Temp °C",),
            'SELECT "Temp °C" FROM "My ""Table""" LIMIT 1',
            21.5,
        ),
        (
            {"table": " s . t ", "field": "f"},
            ("f",),
            'SELECT "f" FROM "s"."t" LIMIT 1',
            21.5,
        ),
        # A % in a name: sent as is without parameters, doubled for
        # psycopg2 with them (round 1, finding 2).
        (
            {"table": "t", "field": '"load (%)"'},
            ("load (%)",),
            'SELECT "load (%)" FROM "t" LIMIT 1',
            21.5,
        ),
        (
            {"table": "t", "field": '"load (%)"', "conditions": {'"k%s"': "x"}},
            ("load (%)",),
            ('SELECT "load (%%)" FROM "t" WHERE "k%%s"=%s LIMIT 1', ["x"]),
            21.5,
        ),
    ],
)
def test_names_are_quoted(identifiers, columns, executed, value):
    db = FakeDatabase(columns=columns, rows=((21.5, 22.5)[: len(columns)],))
    prop = _build("postgresql", _database_property(propertyIdentifiers=identifiers))

    assert _polled(prop, _postgresql(db)) == value
    assert db.executed == [*BEFORE, executed, *AFTER]


def test_condition_values_are_bound_as_data():
    """A condition value is data: a backslash, a quote or a ``;`` in it is
    sent as a parameter, not as SQL (round 3, finding 9)."""
    db = FakeDatabase()
    value = "C:\\data\\o'brien; x"
    prop = _build(
        "postgresql",
        _database_property(
            propertyIdentifiers={
                "table": "t",
                "field": "f",
                "conditions": {"path": value, "n": 5},
            }
        ),
    )

    assert _polled(prop, _postgresql(db)) == 21.5
    assert db.executed == [
        *BEFORE,
        ('SELECT "f" FROM "t" WHERE "path"=%s AND "n"=%s LIMIT 1', [value, "5"]),
        *AFTER,
    ]


def test_identifier_fields_with_the_same_label_are_kept():
    """Configured fields are the value's keys, not the result labels: ``id``
    and ``t.id`` both answer as ``id`` (round 3, finding 10)."""
    db = FakeDatabase(columns=("id", "id"), rows=((1, 2),))
    prop = _build(
        "postgresql",
        _database_property(propertyIdentifiers={"table": "t", "field": ["id", "t.id"]}),
    )

    assert _polled(prop, _postgresql(db)) == {"id": 1, "t.id": 2}


def test_a_server_without_standard_conforming_strings_is_refused(caplog):
    db = FakeDatabase()
    db.standard_conforming_strings = "off"
    prop = _build("postgresql", _database_property(query=QUERY))

    with caplog.at_level(logging.ERROR, logger="sindit"):
        assert _polled(prop, _postgresql(db)) is None

    assert db.executed == []
    assert "standard_conforming_strings" in caplog.text


def test_neither_query_nor_identifiers_is_not_built_and_logged(caplog):
    with caplog.at_level(logging.ERROR, logger="sindit"):
        prop = _build("postgresql", _database_property(query="  "))

    assert prop is None
    assert node_ref(PROPERTY) in caplog.text


# BE-48


class FakeQueryAPI:
    """Answers a Flux query as InfluxDB does after the connector's pivot: a
    column per field, named after it."""

    def __init__(self, field="temperature"):
        self.calls = []
        self.field = field

    def query_data_frame(self, query, org=None):
        self.calls.append((query, org))
        return pd.DataFrame(
            {
                "_time": [pd.Timestamp.now(tz="UTC")],
                "_measurement": ["climate"],
                self.field: [7.0],
            }
        )


def _influxdb(org=None, field="temperature"):
    connector = connector_factory.create(
        key="influxdb",
        host="influx.invalid",
        port=8086,
        token="only-for-this-test",
        uri=EX + "influxdb-connection",
        kg_connector=None,
        configuration={} if org is None else {"org": org},
    )
    query_api = FakeQueryAPI(field)
    connector.client = types.SimpleNamespace(query_api=lambda: query_api)
    return connector, query_api


def _timeseries_property(identifiers):
    fields = {} if identifiers is None else {"timeseriesIdentifiers": identifiers}
    return TimeseriesProperty(
        uri=PROPERTY, label="Pressure", propertyConnection={"uri": CONNECTION}, **fields
    )


def test_an_influxdb_property_with_two_of_four_selectors_builds():
    connector, query_api = _influxdb()
    prop = _build(
        "influxdb", _timeseries_property({"bucket": "b", "field": "temperature"})
    )

    assert isinstance(prop, InfluxDBProperty)
    assert _polled(prop, connector) == 7.0
    ((query, org),) = query_api.calls
    assert 'from(bucket: "b")' in query and 'r["_field"] == "temperature"' in query
    assert "_measurement" not in query
    assert org is None  # the client's


def test_without_org_the_connections_org_is_used(monkeypatch):
    """An InfluxDB connection's ``configuration.org`` is its client's
    organization, which a property naming none queries."""
    clients = []

    class FakeClient:
        def __init__(self, **kwargs):
            clients.append(kwargs)

        def ping(self):
            return False

    monkeypatch.setattr(connector_influxdb, "InfluxDBClient", FakeClient)
    connector, _ = _influxdb(org="factory-org")
    connector.client = None

    with pytest.raises(ConnectionError):
        connector.start()

    assert connector.org == "factory-org"
    assert clients[0]["org"] == "factory-org"


@pytest.mark.parametrize(
    "identifiers",
    [None, {"measurement": "m", "field": "f"}, {"bucket": "b", "measurement": "m"}],
)
def test_an_influxdb_property_without_bucket_or_field_is_logged(identifiers, caplog):
    with caplog.at_level(logging.ERROR, logger="sindit"):
        prop = _build("influxdb", _timeseries_property(identifiers))

    assert prop is None
    assert node_ref(PROPERTY) in caplog.text


def test_an_influxdb_connector_without_configuration_has_no_org():
    connector, _ = _influxdb()

    assert isinstance(connector, InfluxDBConnector)
    assert connector.org is None


# BE-49


def test_a_failing_background_build_is_logged_at_error(database, caplog, monkeypatch):
    api = database.api
    _post_connection(api)

    def fail(**kwargs):
        raise RuntimeError("the build failed")

    monkeypatch.setattr(property_factory, "create", fail)
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        _post_query_property(api)

    (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert node_ref(PROPERTY) in record.getMessage()
    assert "RuntimeError" in record.getMessage()
    # The error's text is not logged (B4.2, BE-31); the frames at DEBUG
    # show this test's source line, which holds it.
    assert all(
        "the build failed" not in r.getMessage()
        for r in caplog.records
        if r.levelno > logging.DEBUG
    )


def test_polled_values_are_not_logged(database, caplog):
    """Database values may be personal data (round 1, finding 5)."""
    api, db = database.api, database.db
    db.rows = ((4242.25,),)
    connector = _post_connection(api)
    _post_query_property(api)

    with caplog.at_level(logging.DEBUG, logger="sindit"):
        connector.notify()

    assert float(_node(api, "alice", PROPERTY).propertyValue) == 4242.25
    assert "4242" not in caplog.text


def test_influxdb_selectors_with_quotes_stay_in_their_strings():
    """Bucket, measurement, field, tag keys and tag values are Flux string
    literals: a quote, a backslash or ``${`` in them cannot end the literal
    or run as Flux (BE-37)."""
    hostile = 'a" or true) |> drop() //${x}\\'
    connector, query_api = _influxdb(field=hostile)
    prop = _build(
        "influxdb",
        TimeseriesProperty(
            uri=PROPERTY,
            label="Pressure",
            propertyConnection={"uri": CONNECTION},
            timeseriesIdentifiers={
                "bucket": hostile,
                "measurement": hostile,
                "field": hostile,
            },
            timeseriesTags={hostile: [hostile, "line\nbreak"], "site": "o'brien"},
        ),
    )

    assert _polled(prop, connector) == 7.0
    ((query, _),) = query_api.calls
    escaped = '"a\\" or true) |> drop() //\\${x}\\\\"'
    assert f"from(bucket: {escaped})" in query
    assert f'r["_measurement"] == {escaped}' in query
    assert f'r["_field"] == {escaped}' in query
    assert f'r[{escaped}] == {escaped} or r[{escaped}] == "line\\nbreak"' in query
    assert 'r["site"] == "o\'brien"' in query
    # Outside the literals, only the connector's own Flux remains.
    outside = re.sub(r'"(?:[^"\\]|\\.)*"', '""', query)
    assert "drop" not in outside and "true" not in outside and "${" not in outside


def test_flux_string_escapes_what_ends_or_interpolates():
    assert connector_influxdb.flux_string('a"b\\c${d}$e\n') == (
        '"a\\"b\\\\c\\${d}$e\\n"'
    )


# B3.7c


@pytest.mark.parametrize(
    "identifiers, executed",
    [
        (
            {"orderBy": "ts"},
            'SELECT "f" FROM "t" ORDER BY "ts" DESC NULLS LAST LIMIT 1',
        ),
        (
            {"orderBy": '"Time %"', "conditions": {"k": "x"}},
            (
                'SELECT "f" FROM "t" WHERE "k"=%s '
                'ORDER BY "Time %%" DESC NULLS LAST LIMIT 1',
                ["x"],
            ),
        ),
    ],
)
def test_the_newest_row_is_read_by_its_order_column(identifiers, executed, caplog):
    """BE-50, decision 27: with ``orderBy``, the row with the largest value in
    that column is read, and one row only is fetched."""
    db = FakeDatabase(rows=((22.5,), (21.5,)))
    with caplog.at_level(logging.WARNING, logger="sindit"):
        prop = _build("postgresql", _identifiers(**identifiers))

    assert _polled(prop, _postgresql(db)) == 22.5
    assert db.executed == [*BEFORE, executed, *AFTER]
    assert "orderBy" not in caplog.text


@pytest.mark.parametrize("order_by", [None, ""])
def test_without_an_order_column_one_row_is_read_and_a_warning_logged(order_by, caplog):
    """Stored properties without ``orderBy`` still work (decision 27): one
    row is read, and building them warns that it is any row."""
    identifiers = {} if order_by is None else {"orderBy": order_by}
    with caplog.at_level(logging.WARNING, logger="sindit"):
        prop = _build("postgresql", _identifiers(**identifiers))
    db = FakeDatabase()

    assert _polled(prop, _postgresql(db)) == 21.5
    assert db.executed == [*BEFORE, 'SELECT "f" FROM "t" LIMIT 1', *AFTER]
    assert node_ref(PROPERTY) in caplog.text and "no orderBy" in caplog.text


class FakeKG:
    """Records the connection status writes; a connector writes nothing
    else about its connection. Calls numbered in ``failing`` raise, as a
    GraphDB error would."""

    def __init__(self, failing=()):
        self.statuses = []
        self.calls = 0
        self.failing = set(failing)

    def set_connection_status(self, uri, is_connected):
        self.calls += 1
        if self.calls in self.failing:
            raise ConnectionError("GraphDB is not available")
        self.statuses.append(is_connected)

    def save_node(self, *args, **kwargs):
        raise AssertionError("a connector saved a whole node")


def _until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _connects(monkeypatch, *answers):
    """psycopg2.connect gives each answer in turn: a database, or an error
    to raise; the last answer stays."""
    answers = list(answers)
    calls = []

    def connect(**kwargs):
        calls.append(kwargs)
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(connector_postgresql.psycopg2, "connect", connect)
    return calls


# The driver's message can name the database account and hosts.
REFUSED = psycopg2.OperationalError('password authentication failed for user "u-4711"')


def _polling(kg, interval=0.01):
    """A PostgreSQL connector polling a property every ``interval``
    seconds, retrying a lost connection as often."""
    connector = PostgreSQLConnector(
        dbname="factory", kg_connector=kg, update_interval=interval
    )
    connector.reconnect_delay = interval
    prop = _build("postgresql", _identifiers())
    prop.update_property_value_to_kg = lambda *args: None
    connector.attach(prop)
    return connector, prop


@pytest.mark.parametrize("lost", ["closed", "probe fails"])
def test_a_lost_postgresql_connection_is_reported_and_reconnected(
    lost, monkeypatch, caplog
):
    """BE-51: the polling thread finds the lost connection (closed, or open
    but not answering, round 1 finding 6), stores the connection as not
    connected, connects again and stores it as connected, and polls the new
    connection; only the status is written, and the driver's error text is
    not logged (round 1 finding 5)."""
    first, second = FakeDatabase(), FakeDatabase(rows=((23.0,),))
    calls = _connects(monkeypatch, first, REFUSED, second)
    kg = FakeKG()
    connector, prop = _polling(kg)
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        connector.start()
        try:
            _until(lambda: prop.value == 21.5)
            assert kg.statuses == [True] and connector.is_connected
            if lost == "closed":
                first.drop()
            else:
                first.failure = psycopg2.OperationalError("no backend")
            _until(lambda: prop.value == 23.0)
            assert connector.connection is second and connector.is_connected
        finally:
            connector.stop(no_update_connection_status=True)
    assert kg.statuses == [True, False, True]
    assert first.closed and len(calls) == 3
    assert calls[0]["connect_timeout"] == connector.connect_timeout
    assert "u-4711" not in caplog.text and "OperationalError" in caplog.text


def test_a_failed_status_write_is_tried_again_and_polling_goes_on(monkeypatch):
    """Round 1 finding 2: a GraphDB error while storing the status neither
    ends the polling thread nor loses the status."""
    first, second = FakeDatabase(), FakeDatabase(rows=((23.0,),))
    _connects(monkeypatch, first, REFUSED, second)
    kg = FakeKG(failing={2})  # the write of the lost connection
    connector, prop = _polling(kg)
    connector.start()
    try:
        _until(lambda: prop.value == 21.5)
        first.drop()
        _until(lambda: prop.value == 23.0)
        assert connector.thread.is_alive()
    finally:
        connector.stop(no_update_connection_status=True)
    assert kg.statuses == [True, False, True]


def test_reconnection_attempts_back_off(monkeypatch):
    """While the server cannot be reached, the attempts are spaced from
    ``reconnect_delay`` seconds, doubled each time up to the maximum."""
    calls = _connects(monkeypatch, REFUSED)
    connector = PostgreSQLConnector(dbname="factory")
    waits = []

    class Stop:
        def is_set(self):
            return len(waits) >= 9

        def wait(self, timeout):
            waits.append(timeout)

    # Started without a connection: the start has just tried.
    connector.update_property(Stop())
    assert waits == [5, 10, 20, 40, 80, 160, 300, 300, 300]
    assert len(calls) == 8


def test_a_failed_postgresql_start_writes_only_the_status_and_retries(
    monkeypatch,
):
    """Follow-up from B2.1b: a connection that cannot connect is stored as
    not connected, and nothing else of the node is written. The polling
    thread keeps trying (round 1 finding 3: a refresh restarting the
    connector during an outage does not end the retries)."""
    calls = _connects(monkeypatch, REFUSED, REFUSED, FakeDatabase())
    kg = FakeKG()
    connector, prop = _polling(kg)
    connector.start()
    try:
        assert kg.statuses == [False] and not connector.is_connected
        # A refresh during the outage restarts it, as setup_connectors does.
        connector.stop(no_update_connection_status=True)
        connector.start()
        _until(lambda: prop.value == 21.5)
    finally:
        connector.stop(no_update_connection_status=True)
    # Each start stores what it found.
    assert kg.statuses == [False, False, True] and len(calls) == 3


def test_starting_a_running_connector_again_does_nothing(monkeypatch):
    """Round 1 finding 4: a second start keeps the running polling thread,
    which the next stop ends."""
    calls = _connects(monkeypatch, FakeDatabase())
    connector = PostgreSQLConnector(dbname="factory", update_interval=30)
    connector.start()
    thread = connector.thread
    connector.start()
    assert connector.thread is thread and len(calls) == 1
    connector.stop()
    thread.join(2)
    assert not thread.is_alive()


class BlockingDatabase(FakeDatabase):
    """A server that stops answering in the middle of a query: the query and
    ``close`` wait until ``release`` is set, as psycopg2's close waits for a
    query running on the connection."""

    def __init__(self):
        super().__init__()
        self.reading = threading.Event()
        self.release = threading.Event()

    def cursor(self):
        cursor = FakeCursor(self)
        execute = cursor.execute

        def blocking_execute(query, params=None):
            if query not in CONTROL and query != "SELECT 1":
                self.reading.set()
                self.release.wait(5)
            execute(query, params)

        cursor.execute = blocking_execute
        return cursor

    def close(self):
        self.release.wait(5)
        super().close()


def test_stop_does_not_wait_for_a_blocked_database(monkeypatch):
    """Round 1 finding 1: stop() returns within ``stop_timeout`` also when
    the driver is blocked in a query; the polling thread closes its
    connection when the query ends."""
    db = BlockingDatabase()
    _connects(monkeypatch, db)
    connector, _ = _polling(FakeKG())
    connector.stop_timeout = 0.1
    connector.start()
    assert db.reading.wait(5)
    thread = connector.thread
    begin = time.monotonic()
    connector.stop(no_update_connection_status=True)
    assert time.monotonic() - begin < 1
    assert not db.closed and thread.is_alive()
    db.release.set()
    thread.join(5)
    assert not thread.is_alive() and db.closed


def _influxdb_client(monkeypatch, reachable=True):
    client = types.SimpleNamespace(
        ping=lambda: reachable,
        close=lambda: None,
        query_api=lambda: FakeQueryAPI(),
    )
    monkeypatch.setattr(connector_influxdb, "InfluxDBClient", lambda **kw: client)
    return client


def test_a_failed_influxdb_start_writes_only_the_status(monkeypatch):
    _influxdb_client(monkeypatch, reachable=False)
    kg = FakeKG()
    connector = InfluxDBConnector(token="only-for-this-test", kg_connector=kg)
    with pytest.raises(ConnectionError):
        connector.start()
    assert kg.statuses == [False] and connector.thread is None


def _blocking_property(started, release):
    """A property whose update waits until ``release`` is set."""
    prop = types.SimpleNamespace(uri=PROPERTY, connector=None)
    prop.attach = lambda connector: None
    prop.cleanup = lambda: None

    def update_value(connector, **kwargs):
        started.set()
        release.wait(5)

    prop.update_value = update_value
    return prop


@pytest.mark.parametrize("kind", ["postgresql", "influxdb"])
def test_stop_returns_promptly(kind, monkeypatch):
    """BE-52: the polling thread waits on the stop event, so stop() returns
    at once instead of after the update interval; while a property is still
    being read, stop() waits at most ``stop_timeout`` seconds."""
    if kind == "postgresql":
        _connects(monkeypatch, FakeDatabase())
        connector = PostgreSQLConnector(dbname="factory", update_interval=30)
    else:
        _influxdb_client(monkeypatch)
        connector = InfluxDBConnector(token="only-for-this-test", update_interval=30)
    started, release = threading.Event(), threading.Event()
    connector.attach(_blocking_property(started, release))
    connector.start()
    assert started.wait(5)
    release.set()
    # The thread now sleeps for the update interval.
    _until(lambda: connector.observers_lock.acquire(blocking=False))
    connector.observers_lock.release()
    thread = connector.thread
    begin = time.monotonic()
    connector.stop()
    assert time.monotonic() - begin < 2
    thread.join(2)
    assert not thread.is_alive()

    # A read in progress: stop() gives up waiting after stop_timeout.
    started.clear()
    release.clear()
    connector.stop_timeout = 0.1
    connector.start()
    assert started.wait(5)
    thread = connector.thread
    begin = time.monotonic()
    connector.stop()
    assert time.monotonic() - begin < 2
    release.set()
    thread.join(2)
    assert not thread.is_alive()


@pytest.mark.parametrize(
    "connector",
    [
        lambda: InfluxDBConnector(token=None),
        lambda: PostgreSQLConnector(dbname="factory"),
    ],
)
def test_stop_before_start_does_not_raise(connector):
    """BE-53: a connector that never started (here: an InfluxDB connection
    without a token) can be stopped, so deleting it works."""
    connector = connector()
    if isinstance(connector, InfluxDBConnector):
        with pytest.raises(ValueError):
            connector.start()
    kg = FakeKG()
    connector.kg_connector = kg
    connector.stop(no_update_connection_status=True)
    assert kg.statuses == []
    connector.stop()
    assert kg.statuses == [False]


def test_a_stopped_thread_does_not_poll_after_a_late_reconnect(monkeypatch):
    """Round 2 finding 10: a polling thread stopped while it reconnects (the
    connect blocked past ``stop_timeout``) neither polls through the next
    thread's connection nor keeps the connection it got."""
    first, late, replacement = FakeDatabase(), FakeDatabase(), FakeDatabase()
    connecting, release = threading.Event(), threading.Event()
    answers = [first, None, replacement]

    def connect(**kwargs):
        answer = answers.pop(0)
        if answer is None:
            connecting.set()
            release.wait(5)
            return late
        return answer

    monkeypatch.setattr(connector_postgresql.psycopg2, "connect", connect)
    connector, prop = _polling(FakeKG())
    connector.stop_timeout = 0.1
    connector.start()
    _until(lambda: prop.value == 21.5)
    old = connector.thread
    first.drop()
    assert connecting.wait(5)
    connector.stop(no_update_connection_status=True)
    connector.start()
    assert connector.connection is replacement
    notifiers = []
    notify = connector.notify

    def recording_notify(**kwargs):
        notifiers.append(threading.current_thread())
        notify(**kwargs)

    connector.notify = recording_notify
    release.set()
    old.join(5)
    try:
        assert not old.is_alive() and late.closed
        assert old not in notifiers and late.executed == []
        assert connector.connection is replacement
    finally:
        connector.stop(no_update_connection_status=True)
