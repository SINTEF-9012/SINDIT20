"""Database properties created from the canvas work (B3.7a).

- X-02: a PostgreSQL ``DatabaseProperty`` with only a ``query`` (what the
  canvas sends, no ``propertyIdentifiers``) is built and polled;
- BE-48: an InfluxDB ``TimeseriesProperty`` with some of its four selectors
  left out is built;
- BE-49: a property update failing in the background is logged at ERROR.

No database: psycopg2's ``connect`` and the InfluxDB connector are fakes. The
route test reuses the in-memory API of test_workspace_isolation.py.
"""

import logging
import types

import pandas as pd
import pytest

import sindit.connectors.connector_postgresql as connector_postgresql
import tests.test_workspace_isolation as isolation
from sindit.connectors.connector_factory import property_factory
from sindit.connectors.connector_influxdb import InfluxDBConnector
from sindit.connectors.connector_postgresql import PostgreSQLConnector
from sindit.connectors.property_influxdb import InfluxDBProperty
from sindit.connectors.property_postgresql import PostgreSQLProperty
from sindit.knowledge_graph.graph_model import DatabaseProperty, TimeseriesProperty

# The in-memory API of test_workspace_isolation.py (module-scoped there too).
api = isolation.api
fresh = isolation.fresh
_auth, _key, _node = isolation._auth, isolation._key, isolation._node

EX = "http://example.org/b3-7a#"
CONNECTION = EX + "postgresql-connection"
PROPERTY = EX + "temperature"
QUERY = "SELECT temperature FROM readings ORDER BY ts DESC LIMIT 1"


class FakeCursor:
    """A psycopg2 cursor answering every query with ``rows``."""

    def __init__(self, db):
        self.db = db
        self.description = None

    def execute(self, query):
        self.db.executed.append(query)
        self.description = [(name,) for name in self.db.columns]
        self._rows = list(self.db.rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeDatabase:
    """Stands in for a psycopg2 connection."""

    def __init__(self, columns=("temperature",), rows=((21.5,),)):
        self.columns = columns
        self.rows = rows
        self.executed = []
        self.session = None

    def set_session(self, **kwargs):
        self.session = kwargs

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        pass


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


# X-02


@pytest.fixture
def database(fresh, monkeypatch):
    """psycopg2 connects to a fake database; the connector's polling thread
    does nothing (the tests poll with ``notify``)."""
    db = FakeDatabase()
    monkeypatch.setattr(connector_postgresql.psycopg2, "connect", lambda **kwargs: db)
    monkeypatch.setattr(PostgreSQLConnector, "update_property", lambda self: None)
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


def test_a_postgresql_property_with_only_a_query_is_created_and_polled(database):
    """The canvas's payload: a query and no propertyIdentifiers."""
    api, db = database.api, database.db
    connector = _post_connection(api)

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
    prop = api.connectors.properties.get(_key(api, "alice", PROPERTY))
    assert isinstance(prop, PostgreSQLProperty)
    assert prop.connector is connector
    connector.notify()
    assert db.executed == [QUERY]
    assert float(_node(api, "alice", PROPERTY).propertyValue) == 21.5


def test_the_connection_session_is_read_only(database):
    _post_connection(database.api)

    assert database.db.session == {"readonly": True, "autocommit": True}


def test_a_query_with_several_columns_gives_a_dictionary():
    connector = PostgreSQLConnector(dbname="factory")
    connector.connection = FakeDatabase(
        columns=("temperature", "humidity"), rows=((21.5, 40), (19.0, 45))
    )
    prop = _build("postgresql", _database_property(query=QUERY))

    assert _polled(prop, connector) == {"temperature": 21.5, "humidity": 40}


def test_a_query_without_rows_leaves_the_value():
    connector = PostgreSQLConnector(dbname="factory")
    connector.connection = FakeDatabase(rows=())
    prop = _build("postgresql", _database_property(query=QUERY))

    assert _polled(prop, connector) is None


def test_a_query_wins_over_identifiers():
    prop = _build(
        "postgresql",
        _database_property(
            query=QUERY, propertyIdentifiers={"table": "t", "field": "f"}
        ),
    )

    assert prop.query == QUERY


def test_identifiers_still_build_without_a_query():
    connector = PostgreSQLConnector(dbname="factory")
    connector.connection = FakeDatabase()
    prop = _build(
        "postgresql",
        _database_property(
            query="  ", propertyIdentifiers={"table": "t", "field": "f"}
        ),
    )

    assert prop.query is None
    assert _polled(prop, connector) == 21.5
    assert connector.connection.executed == ["SELECT f FROM t"]


def test_neither_query_nor_identifiers_is_not_built_and_logged(caplog):
    with caplog.at_level(logging.ERROR, logger="sindit"):
        prop = _build("postgresql", _database_property())

    assert prop is None
    assert PROPERTY in caplog.text


# BE-48


class FakeInfluxDB(InfluxDBConnector):
    """Answers ``query_field`` with one row and records its arguments."""

    def __init__(self):
        super().__init__()
        self.queried = []

    def query_field(self, **kwargs):
        self.queried.append(kwargs)
        return pd.DataFrame({"_time": [pd.Timestamp.now(tz="UTC")], "_value": [7.0]})


def _timeseries_property(identifiers):
    fields = {} if identifiers is None else {"timeseriesIdentifiers": identifiers}
    return TimeseriesProperty(
        uri=PROPERTY, label="Pressure", propertyConnection={"uri": CONNECTION}, **fields
    )


@pytest.mark.parametrize(
    "identifiers",
    [{"bucket": "b", "measurement": "m"}, {"bucket": "b", "field": "_value"}],
)
def test_an_influxdb_property_with_two_of_four_selectors_builds(identifiers):
    connector = FakeInfluxDB()
    prop = _build("influxdb", _timeseries_property(identifiers))

    assert isinstance(prop, InfluxDBProperty)
    assert _polled(prop, connector) == 7.0
    (queried,) = connector.queried
    for name in ("bucket", "measurement", "field", "org"):
        assert queried[name] == identifiers.get(name)


@pytest.mark.parametrize(
    "identifiers", [None, {"measurement": "m", "field": "f"}, {"bucket": "b"}]
)
def test_an_influxdb_property_without_bucket_or_selector_is_logged(identifiers, caplog):
    with caplog.at_level(logging.ERROR, logger="sindit"):
        prop = _build("influxdb", _timeseries_property(identifiers))

    assert prop is None
    assert PROPERTY in caplog.text


# BE-49


def test_a_failing_background_build_is_logged_at_error(database, caplog, monkeypatch):
    api = database.api
    _post_connection(api)

    def fail(**kwargs):
        raise RuntimeError("the build failed")

    monkeypatch.setattr(property_factory, "create", fail)
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        response = api.client.post(
            "/kg/database_property",
            json={
                "uri": PROPERTY,
                "propertyConnection": {"uri": CONNECTION},
                "query": QUERY,
            },
            headers=_auth(api, "alice"),
        )

    assert response.status_code == 200, response.text
    (record,) = [r for r in caplog.records if "the build failed" in r.getMessage()]
    assert record.levelno == logging.ERROR
    assert PROPERTY in record.getMessage()
