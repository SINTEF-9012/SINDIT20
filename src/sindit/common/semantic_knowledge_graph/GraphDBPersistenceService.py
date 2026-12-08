import json
import logging
import socket
import threading
import time

import requests
from requests.adapters import HTTPAdapter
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


class _ReadyProbe:
    """One readiness request (``ASK {}``) that ``cancel`` ends at any point.

    It is sent with ``requests`` like every GraphDB request (same proxies,
    CA bundle and Basic auth from the environment), through a session of
    its own whose adapter registers each socket it opens once connected.
    ``cancel`` shuts that socket down, which wakes a blocked read of a
    proxy's ``CONNECT`` answer, the TLS handshake, the headers or the body.
    The probe keeps its own duplicate of the descriptor, so this works also
    after TLS wrapping detached the socket and after ``http.client`` dropped
    the connection's reference (``Connection: close``)."""

    def __init__(self, url: str, username: str, password: str, deadline: float):
        self.deadline = deadline
        self.answer = None
        self._url = url
        self._auth = (username, password)
        self._lock = threading.Lock()
        self._sockets = []
        self._cancelled = False
        self._done = False

    def register(self, sock) -> None:
        """Keep a duplicate of ``sock``'s descriptor: TLS wrapping detaches
        ``sock`` itself, and shutting the duplicate down ends the shared
        connection."""
        duplicate = sock.dup()
        with self._lock:
            if self._done:
                duplicate.close()
                return
            self._sockets.append(duplicate)
            if self._cancelled:  # connected after the deadline
                self._shut(duplicate)

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            for duplicate in self._sockets:
                self._shut(duplicate)

    @staticmethod
    def _shut(sock) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # already closed

    def run(self) -> None:
        try:
            self.answer = self._ask()
        except Exception:  # noqa: BLE001 - any failure (RecursionError too)
            self.answer = False
        finally:
            with self._lock:  # never shut down a descriptor closed here
                self._done = True
                for duplicate in self._sockets:
                    duplicate.close()
                self._sockets.clear()

    def _ask(self) -> bool:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return False
        with requests.Session() as session:
            adapter = _RegisteringAdapter(self.register)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            with session.post(
                self._url,
                data={"query": "ASK {}"},
                headers={
                    "Accept": "application/sparql-results+json",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                timeout=remaining,
                auth=self._auth,
                stream=True,
                allow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    return False
                body = bytearray()
                for chunk in response.iter_content(1024):
                    body += chunk
                    if len(body) > READY_MAX_BODY:
                        return False
        if time.monotonic() > self.deadline:
            return False
        answer = json.loads(bytes(body))
        return isinstance(answer, dict) and answer.get("boolean") is True


class _RegisteringAdapter(HTTPAdapter):
    """An adapter (no retries) that passes every socket its connections
    open to ``register`` (for ``_ReadyProbe.cancel``) as soon as it is
    connected, before a proxy tunnel (``CONNECT``) or TLS handshake reads
    from it."""

    def __init__(self, register):
        super().__init__(max_retries=0)
        self._register = register

    # ``send`` gets its pool from one of these, by requests version:
    # ``get_connection`` (< 2.32.0), ``_get_connection`` (2.32.0 and
    # 2.32.1), ``get_connection_with_tls_context`` (2.32.2 and later).
    def get_connection_with_tls_context(self, *args, **kwargs):
        return self._registering(
            super().get_connection_with_tls_context(*args, **kwargs)
        )

    def _get_connection(self, *args, **kwargs):
        return self._registering(super()._get_connection(*args, **kwargs))

    def get_connection(self, *args, **kwargs):
        return self._registering(super().get_connection(*args, **kwargs))

    def _registering(self, pool):
        if getattr(pool, "_registers_sockets", False):
            return pool
        new_conn, register = pool._new_conn, self._register

        def registering_conn():
            conn = new_conn()
            new_sock = conn._new_conn  # urllib3: connect() opens it first

            def new_sock_and_register():
                sock = new_sock()
                register(sock)
                return sock

            conn._new_conn = new_sock_and_register
            return conn

        pool._new_conn = registering_conn
        pool._registers_sockets = True
        return pool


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

        Each check runs in its own probe thread; at the deadline the caller
        stops waiting and shuts the probe's socket down, which ends a probe
        still connecting or reading (headers or body) at once, however
        GraphDB or a proxy trickles its answer. Name resolution is bounded
        by the resolver only."""
        timeout = min(timeout, self.__timeout)
        probe = _ReadyProbe(
            self.__sparql_endpoint,
            self.__username,
            self.__password,
            deadline=time.monotonic() + timeout,
        )
        thread = threading.Thread(target=probe.run, name="graphdb-ready", daemon=True)
        thread.start()
        thread.join(max(0.0, probe.deadline - time.monotonic()))
        probe.cancel()
        return probe.answer is True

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
