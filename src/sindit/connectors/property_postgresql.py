# from abc import ABC, abstractmethod
from sindit.connectors.connector import Connector, Property
from datetime import datetime
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.knowledge_graph.graph_model import DatabaseProperty
from sindit.util.log import logger, node_ref
from sindit.connectors.connector_postgresql import (
    PostgreSQLConnector,
    check_read_query,
    select_query,
)
from sindit.connectors.connector_factory import ObjectBuilder, property_factory


class PostgreSQLProperty(Property):
    def __init__(
        self,
        uri: str,
        table: str = None,
        field: str = None,
        conditions: dict = None,
        kg_connector: SINDITKGConnector = None,
        query: str = None,
        order_by: str = None,
    ):
        """A property read from ``table``/``field`` (with ``conditions``), or,
        when ``query`` is given, from the first row of that SQL query (X-02):
        one column gives its value, several a dictionary by column name.
        With ``order_by`` (a column name), the table's row with the largest
        value in it is read, else any row (BE-50).

        Raises ValueError for a table, field or condition name that is not
        one (``select_query``, BE-37)."""
        self.uri = str(uri)
        self.query = query
        self.table = table
        self.field = field
        self.conditions = conditions
        self.order_by = order_by
        # The names are quoted, the condition values bound as parameters.
        self.select = None
        if query is None:
            self.select = select_query(table, field, conditions, order_by)
        self.kg_connector = kg_connector
        self.timestamp = None
        self.value = None

    def update_value(self, connector: Connector, **kwargs) -> None:
        """
        Receive update from the PostgreSQL connector
        and query the database for the property value.
        """
        if self.connector is not None:
            postgresql_connector: PostgreSQLConnector = connector
            if self.query is not None:
                self._update_from_query(postgresql_connector)
                return

            # Condition values are data: bound as parameters (compared as
            # text, as before), so any text works and none adds to the
            # statement.
            params = None
            if self.conditions:
                params = [str(v) for v in self.conditions.values()]

            # Execute the query; one row is fetched (BE-50).
            result = postgresql_connector.read(self.select, params, limit=1)[1]

            if result:
                result_row = result[0]  # Fetch the first row of the result
                self.timestamp = datetime.now()

                # Check if the field is a list or a single value
                if isinstance(self.field, list):
                    # Create a dictionary with field names
                    # as keys and their respective values
                    self.value = {
                        self.field[i]: result_row[i] for i in range(len(self.field))
                    }
                else:
                    # Single field case, just return the scalar value
                    self.value = result_row[0]

                # Log and update value in the knowledge graph
                # Values may be personal data: not logged.
                logger.debug(
                    f"Property {node_ref(self.uri)} updated, timestamp {self.timestamp}"
                )

                self.update_property_value_to_kg(self.uri, self.value, self.timestamp)
            else:
                logger.debug(f"No data found for property {node_ref(self.uri)}")

    def _update_from_query(self, postgresql_connector: PostgreSQLConnector) -> None:
        """Read the value from the first row of ``self.query``."""
        columns, row = postgresql_connector.query_first_row(self.query)
        if row is None:
            logger.debug(f"No data found for property {node_ref(self.uri)}")
            return
        self.timestamp = datetime.now()
        if len(row) == 1:
            self.value = row[0]
        else:
            self.value = {column: value for column, value in zip(columns, row)}
        logger.debug(
            f"Property {node_ref(self.uri)} updated ({len(row)} columns), "
            f"timestamp {self.timestamp}"
        )
        self.update_property_value_to_kg(self.uri, self.value, self.timestamp)

    def attach(self, connector: Connector) -> None:
        """
        Attach the property to the PostgreSQL connector.
        """
        pass


class PostgreSQLPropertyBuilder(ObjectBuilder):
    def build(self, uri, kg_connector, node, **kwargs) -> PostgreSQLProperty:
        """
        Build a PostgreSQLProperty instance.
        """
        if isinstance(node, DatabaseProperty):
            property_identifiers = node.propertyIdentifiers
            if not isinstance(property_identifiers, dict):
                property_identifiers = {}
            table = property_identifiers.get("table")
            field = property_identifiers.get("field")
            conditions = property_identifiers.get("conditions")
            order_by = property_identifiers.get("orderBy")
            if order_by == "":
                order_by = None  # an empty orderBy counts as none

            if table is None or field is None:
                # The canvas sends only a query (X-02). Nodes with table and
                # field read them as before, also if they have a query.
                query = node.query
                query = str(query).strip() if query is not None else ""
                if query:
                    try:
                        check_read_query(query)
                    except ValueError as e:
                        logger.error(
                            f"Node {node_ref(uri)} has an unusable query ({e}), "
                            "cannot create PostgreSQLProperty."
                        )
                        return None
                    return PostgreSQLProperty(
                        uri=uri, query=query, kg_connector=kg_connector
                    )
                logger.error(
                    f"Node {node_ref(uri)} has no query and is missing table or field "
                    "identifiers, cannot create PostgreSQLProperty."
                )
                return None

            try:
                new_property = PostgreSQLProperty(
                    uri=uri,
                    table=table,
                    field=field,
                    conditions=conditions,
                    kg_connector=kg_connector,
                    order_by=order_by,
                )
            except ValueError as e:
                logger.error(
                    f"Node {node_ref(uri)} has unusable identifiers ({e}), "
                    "cannot create PostgreSQLProperty."
                )
                return None

            if order_by is None:
                logger.warning(
                    f"Node {node_ref(uri)} has no orderBy in its propertyIdentifiers: "
                    "it reads any row of its table, not the newest"
                )
            return new_property
        else:
            logger.error(
                f"Node {node_ref(uri)} is not an instance of DatabaseProperty, "
                "cannot create PostgreSQLProperty."
            )
            return None


property_factory.register_builder(PostgreSQLConnector.id, PostgreSQLPropertyBuilder())
