class SemanticKGPersistenceService:
    """
    Interface for the Semantic Knowledge Graph Persistence Service
    """

    def is_connected(self) -> bool:
        """
        Check if the service is connected to the database.
        :return: True if connected, False otherwise

        """
        pass

    def is_ready(self) -> bool:
        """
        Check, once and within a few seconds, whether the database answers
        a trivial query (the readiness check).
        :return: True if it answered, False otherwise
        """
        pass

    def graph_query(self, query: str, accept_content: str) -> any:
        """
        Execute a query on the graph database, including SELECT, CONSTRUCT,
        ASK, DESCRIBE queries.
        :param query: The query to be executed
        :param accept_content: The content type of the response. Accepted values:
            application/sparql-results+json, application/sparql-results+xml, text/csv
        :return: The result of the query.
        :raises: an error (``GraphDBQueryError`` for GraphDB) if the query
            failed or got no answer; a failure is never returned as a result.
        """
        pass

    def graph_update(self, update: str) -> any:
        """
        Execute an update query on the graph database, including INSERT, DELETE queries.
        :param update: The update query to be executed
        :return: a truthy result (with ``ok`` true, for an HTTP response)
            if the update was applied.
        :raises: an error (``GraphDBQueryError`` for GraphDB) if the update
            failed or got no answer. Callers also treat a falsy result, or
            one with ``ok`` false, as a failure.
        """
        pass
