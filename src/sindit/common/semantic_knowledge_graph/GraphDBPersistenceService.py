import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

import requests
from sindit.common.semantic_knowledge_graph.SemanticKGPersistenceService import (
    SemanticKGPersistenceService,
)
from sindit.util.client_api import ClientAPI
from sindit.util.log import log_error, logger


class GraphDBQueryError(RuntimeError):
    """GraphDB answered a query with an HTTP error, or not at all."""


class GraphDBTimeoutError(GraphDBQueryError):
    """GraphDB did not connect or answer within the configured timeout."""


class GraphDBConfigurationError(RuntimeError):
    """GraphDB refused the credentials or does not know the repository: a
    retry would not help (BE-76)."""


class GraphDBUnavailableError(RuntimeError):
    """GraphDB did not answer the health check in the allowed attempts."""


# Seconds to wait for GraphDB to connect and to answer a query or update
# (environment variable GRAPHDB_TIMEOUT, BE-25).
DEFAULT_GRAPHDB_TIMEOUT = 60.0

# Startup waits for GraphDB this many attempts, this many seconds apart
# (about five minutes), then stops (BE-76).
CONNECT_ATTEMPTS = 30
CONNECT_RETRY_DELAY = 10.0
# Health check answers that no retry changes: credentials or repository.
PERMANENT_STATUSES = (401, 403, 404)

# Seconds the readiness check waits for GraphDB, and the most of its answer
# it reads (an ``ASK`` result is a few dozen bytes) (BE-77).
READY_TIMEOUT = 5.0
READY_MAX_BODY = 4096


class GraphDBPersistenceService(SemanticKGPersistenceService):
    def __init__(
        self,
        host: str,
        port: str,
        repository: str,
        username: str = "",
        password: str = "",
        timeout: float = DEFAULT_GRAPHDB_TIMEOUT,
    ):
        # Validate inputs
        if not timeout > 0:
            raise ValueError("GraphDB timeout must be a positive number of seconds")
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
        self.__timeout = float(timeout)
        self.__connected = False
        self.__health_check_uri = f"{self.__sparql_endpoint}/health"
        # Not connected here: ``connect()`` waits for GraphDB at startup
        # (run_sindit.py), so importing the API needs no GraphDB (BE-76).

        self.__client_api = ClientAPI(self.__sparql_endpoint)
        # The readiness probe's thread (started on first use).
        self.__ready_probes = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="graphdb-ready"
        )

    def connect(
        self,
        attempts: int = CONNECT_ATTEMPTS,
        retry_delay: float = CONNECT_RETRY_DELAY,
    ):
        """Wait until GraphDB answers the repository's health check.

        Raises ``GraphDBConfigurationError`` at once when GraphDB refuses the
        credentials or does not know the repository (HTTP 401, 403, 404),
        and ``GraphDBUnavailableError`` after ``attempts`` failed attempts
        (no answer or another error status), ``retry_delay`` seconds apart
        (BE-76). Logs neither the URL nor GraphDB's answer.
        """
        for attempt in range(1, attempts + 1):
            logger.info(
                "Connecting to GraphDB (attempt %d of %d)...", attempt, attempts
            )
            try:
                response = requests.get(
                    self.__health_check_uri,
                    timeout=5,
                    auth=(self.__username, self.__password),
                )
            except requests.RequestException as e:
                log_error("GraphDB not reachable", e, level=logging.WARNING)
            else:
                if response.ok:
                    self.__connected = True
                    logger.info("Connected to GraphDB.")
                    return
                status = response.status_code
                if status in PERMANENT_STATUSES:
                    logger.error(
                        "GraphDB refused the repository health check with HTTP "
                        "%d: check GRAPHDB_USERNAME, GRAPHDB_PASSWORD and the "
                        "repository name",
                        status,
                    )
                    raise GraphDBConfigurationError(
                        f"GraphDB health check refused with HTTP {status}"
                    )
                logger.warning("GraphDB health check answered HTTP %d", status)
            if attempt < attempts:
                logger.info("Trying GraphDB again in %g seconds", retry_delay)
                time.sleep(retry_delay)
        raise GraphDBUnavailableError(
            f"GraphDB did not answer the health check in {attempts} attempts"
        )

    def is_ready(self, timeout: float = READY_TIMEOUT) -> bool:
        """Whether GraphDB answers ``ASK {}`` on the repository with a SPARQL
        JSON result ``true``, in one attempt, within ``timeout`` seconds (at
        most the configured timeout) from the call (BE-77).

        The probe runs in this service's probe thread, so the caller's wait
        ends at the deadline also when GraphDB keeps sending without
        finishing; the probe itself stops reading at the deadline (at most
        one read timeout later). A probe still running makes the next one
        wait, and it answers False if the wait reaches its deadline."""
        timeout = min(timeout, self.__timeout)
        deadline = time.monotonic() + timeout
        probe = self.__ready_probes.submit(self._ask_true, deadline)
        try:
            return probe.result(timeout=max(0.0, deadline - time.monotonic()))
        except FutureTimeout:
            probe.cancel()
            return False

    def _ask_true(self, deadline: float) -> bool:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            with requests.post(
                self.__sparql_endpoint,
                data={"query": "ASK {}"},
                headers={
                    "Accept": "application/sparql-results+json",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                timeout=remaining,
                auth=(self.__username, self.__password),
                stream=True,
            ) as response:
                if response.status_code != 200:
                    return False
                body = bytearray()
                for chunk in response.iter_content(1024):
                    body += chunk
                    if time.monotonic() > deadline or len(body) > READY_MAX_BODY:
                        return False
            answer = json.loads(bytes(body))
        except (requests.RequestException, ValueError):
            return False
        return isinstance(answer, dict) and answer.get("boolean") is True

    def is_connected(self) -> bool:
        return self.__connected

    def _post(self, what: str, relative_path: str, **kwargs):
        """POST to GraphDB with the configured timeout. A request past it is
        not retried (an update may have been applied) and raises
        ``GraphDBTimeoutError``; the worker never waits forever (BE-25)."""
        try:
            return self.__client_api.post(
                relative_path,
                retries=5,
                retry_timeouts=False,
                timeout=self.__timeout,
                auth=(self.__username, self.__password),
                **kwargs,
            )
        except requests.Timeout:
            raise GraphDBTimeoutError(
                f"GraphDB {what} got no answer within {self.__timeout:g} s"
            ) from None
        except requests.RequestException:
            # The retries ended without an answer (BE-26); the request
            # error's text quotes the URL.
            raise GraphDBQueryError(f"GraphDB {what} got no response") from None

    def graph_query(self, query: str, accept_content: str) -> any:
        data = {
            "query": query,
        }
        headers = {
            "Accept": accept_content,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        response = self._post("query", "", data=data, headers=headers)
        # An HTTP error is not an answer (an empty body would read as "no
        # results"), so it raises without the body (BE-21).
        if response is None:
            raise GraphDBQueryError("GraphDB query got no response")
        status = getattr(response, "status_code", None)
        if status is not None and not 200 <= status < 300:
            raise GraphDBQueryError(f"GraphDB query failed with HTTP {status}")
        try:
            return response.text  # type: ignore[attr-defined]
        except AttributeError:
            return response  # already a str

    def graph_update(self, update: str) -> bool:
        data = {
            "update": update,
        }
        response = self._post(
            "update",
            "/statements",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            # headers={"Content-Type": "application/sparql-update"},
        )
        # As for queries: a failed update raises, without GraphDB's body,
        # instead of returning a response callers read the body of (BE-32).
        if response is None:
            raise GraphDBQueryError("GraphDB update got no response")
        status = getattr(response, "status_code", None)
        if status is not None and not 200 <= status < 300:
            raise GraphDBQueryError(f"GraphDB update failed with HTTP {status}")
        return response
