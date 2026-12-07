import time

import requests
from sindit.common.semantic_knowledge_graph.SemanticKGPersistenceService import (
    SemanticKGPersistenceService,
)
from sindit.util.client_api import ClientAPI
from sindit.util.log import logger


class GraphDBQueryError(RuntimeError):
    """GraphDB answered a query with an HTTP error, or not at all."""


class GraphDBPersistenceService(SemanticKGPersistenceService):
    def __init__(
        self,
        host: str,
        port: str,
        repository: str,
        username: str = "",
        password: str = "",
    ):
        # Validate inputs
        if not host:
            raise ValueError("Host cannot be empty")
        if not repository:
            raise ValueError("Repository cannot be empty")

        # Construct base URL with proper scheme and port handling
        if host.startswith("http://") or host.startswith("https://"):
            # Host already has scheme
            base_url = host.rstrip("/")
        else:
            # Add http:// scheme
            base_url = f"http://{host}"

        # Add port if provided and not already in host
        if port and ":" not in host.split("//")[-1]:
            base_url = f"{base_url}:{port}"

        # Construct SPARQL endpoint
        self.__sparql_endpoint = f"{base_url}/repositories/{repository}"
        self.__repository = repository
        self.__username = username
        self.__password = password
        self.__connected = False
        self._connect()

        self.__client_api = ClientAPI(self.__sparql_endpoint)

    def _connect(self):
        self.__health_check_uri = f"{self.__sparql_endpoint}/health"

        while not self.__connected:
            try:
                logger.info("Connecting to GraphDB...")
                logger.debug(f"Trying to connect to uri {self.__health_check_uri}.")

                response = requests.get(
                    self.__health_check_uri,
                    timeout=5,
                    auth=(self.__username, self.__password),
                )
                if not response.ok:
                    raise Exception(
                        "Failed to connect to "
                        + f"{self.__health_check_uri}. "
                        + f"Response: {response.content}"
                    )

                self.__connected = True

                logger.info("Connected to GraphDB.")
            except Exception as e:
                logger.error(
                    "GraphDB unavailable or Authentication invalid!. "
                    + f"Reason: {e}. Trying again in 10 seconds..."
                )
                time.sleep(10)

    def is_connected(self) -> bool:
        return self.__connected

    def graph_query_old(self, query: str, accept_content: str) -> any:
        params = {
            "query": query,
        }
        headers = {"Accept": accept_content}
        response = self.__client_api.get_str(
            "",
            params=params,
            headers=headers,
            retries=5,
            auth=(self.__username, self.__password),
        )
        return response

    def graph_query(self, query: str, accept_content: str) -> any:
        data = {
            "query": query,
        }
        headers = {
            "Accept": accept_content,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        response = self.__client_api.post(
            "",
            data=data,
            headers=headers,
            retries=5,
            auth=(self.__username, self.__password),
        )
        # ClientAPI.post returns a requests.Response, or None after failed
        # retries; an HTTP error is not an answer (an empty body would read as
        # "no results"), so it raises without the body (BE-21).
        if response is None:
            raise GraphDBQueryError("GraphDB query got no response")
        status = getattr(response, "status_code", None)
        if status is not None and not 200 <= status < 300:
            raise GraphDBQueryError(f"GraphDB query failed with HTTP {status}")
        try:
            return response.text  # type: ignore[attr-defined]
        except AttributeError:
            return response  # already a str

    def graph_update_old(self, update: str) -> bool:
        params = {
            "update": update,
        }
        response = self.__client_api.post(
            "/statements",
            params=params,
            retries=5,
            auth=(self.__username, self.__password),
        )

        return response

    def graph_update(self, update: str) -> bool:
        data = {
            "update": update,
        }
        response = self.__client_api.post(
            "/statements",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            # headers={"Content-Type": "application/sparql-update"},
            retries=5,
            auth=(self.__username, self.__password),
        )

        return response
