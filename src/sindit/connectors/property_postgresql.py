# from abc import ABC, abstractmethod
from sindit.connectors.connector import Connector, Property
from datetime import datetime
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.knowledge_graph.graph_model import DatabaseProperty
from sindit.util.log import logger
from sindit.connectors.connector_postgresql import (
    PostgreSQLConnector,
    check_read_query,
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
    ):
        """A property read from ``table``/``field`` (with ``conditions``), or,
        when ``query`` is given, from the first row of that SQL query (X-02):
        one column gives its value, several a dictionary by column name."""
        self.uri = str(uri)
        self.query = query
        self.table = table
        self.field = field
        self.conditions = conditions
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

            # Build query based on table, field, and conditions
            if isinstance(self.field, list):
                fields_str = ", ".join(self.field)  # Join fields for multiple selection
            else:
                fields_str = self.field  # Single field

            query = f"SELECT {fields_str} FROM {self.table}"
            params = None

            # Adding conditions to the query if they exist. Their values are
            # data: bound as parameters (compared as text, as before), so
            # any text works and none adds to the statement.
            if self.conditions:
                query = query.replace("%", "%%")
                condition_str = " AND ".join(
                    [f"{str(k).replace('%', '%%')}=%s" for k in self.conditions]
                )
                query += f" WHERE {condition_str}"
                params = [str(v) for v in self.conditions.values()]

            # query += " ORDER BY id DESC LIMIT 1;"
            # Assuming 'id' or primary key exists to get the latest entry

            # Execute the query
            result = postgresql_connector.query(query, params)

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
                logger.debug(f"Property {self.uri} updated, timestamp {self.timestamp}")

                self.update_property_value_to_kg(self.uri, self.value, self.timestamp)
            else:
                logger.debug(f"No data found for property {self.uri}")

    def _update_from_query(self, postgresql_connector: PostgreSQLConnector) -> None:
        """Read the value from the first row of ``self.query``."""
        columns, row = postgresql_connector.query_first_row(self.query)
        if row is None:
            logger.debug(f"No data found for property {self.uri}")
            return
        self.timestamp = datetime.now()
        if len(row) == 1:
            self.value = row[0]
        else:
            self.value = {column: value for column, value in zip(columns, row)}
        logger.debug(
            f"Property {self.uri} updated ({len(row)} columns), "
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
                            f"Node {uri} has an unusable query ({e}), "
                            "cannot create PostgreSQLProperty."
                        )
                        return None
                    return PostgreSQLProperty(
                        uri=uri, query=query, kg_connector=kg_connector
                    )
                logger.error(
                    f"Node {uri} has no query and is missing table or field "
                    "identifiers, cannot create PostgreSQLProperty."
                )
                return None

            new_property = PostgreSQLProperty(
                uri=uri,
                table=table,
                field=field,
                conditions=conditions,
                kg_connector=kg_connector,
            )

            return new_property
        else:
            logger.error(
                f"Node {uri} is not an instance of DatabaseProperty, "
                "cannot create PostgreSQLProperty."
            )
            return None


property_factory.register_builder(PostgreSQLConnector.id, PostgreSQLPropertyBuilder())
