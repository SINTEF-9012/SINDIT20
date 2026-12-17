"""Start the backend.

From a checkout or in the Docker image: ``python src/sindit/run_sindit.py``
(settings from ``dev_environment_backend.env`` outside Docker, a variable set in
the shell taking precedence). The package's command ``sindit``
(``sindit/cli.py``, decision 61) starts it through :func:`serve` too, with its
settings from environment variables only.
"""

import asyncio
import os
import sys

import uvicorn

from sindit.util.environment_and_configuration import (
    get_environment_variable,
    get_environment_variable_bool,
    get_environment_variable_int,
)
from sindit.util.log import logger

# uvicorn's exit status when the server does not start.
STARTUP_FAILURE = 3


def set_log_level() -> None:
    logger.setLevel(
        get_environment_variable("LOG_LEVEL", optional=True, default="INFO")
    )


def load_checkout_settings() -> None:
    """Outside Docker, load the development settings of the checkout."""
    if not get_environment_variable_bool("DOCKER_ENV", optional=True, default=False):
        from dotenv import load_dotenv

        _env_path = os.path.join(
            os.path.dirname(__file__),
            "environment_and_configuration/dev_environment_backend.env",
        )
        load_dotenv(_env_path)
        set_log_level()
        logger.info("Loading environment variables from dev_environment_backend.env")
    else:
        set_log_level()
        logger.info("Running in Docker, using environment variables from Dockerfile")


def serve() -> None:
    """Wait for GraphDB (and an unsealed HashiCorp Vault), then serve the API
    until it is stopped."""
    # Before the API modules are imported, as when importing connected:
    # waits for GraphDB, stops on a permanent configuration error (BE-76).
    from sindit.initialize_kg_connectors import connect_at_startup

    connect_at_startup()

    # Then, with HashiCorp Vault, waits until it is unsealed: the startup
    # reads secrets (B9.8b).
    from sindit.initialize_vault import wait_for_vault_at_startup

    wait_for_vault_at_startup()

    # Importing them adds their routes to the app.
    from sindit.api import ai_deployment_endpoints  # noqa: F401
    from sindit.api import ai_inference_endpoints  # noqa: F401
    from sindit.api import authentication_endpoints  # noqa: F401
    from sindit.api import connection_endpoints  # noqa: F401
    from sindit.api import dataspace_endpoints  # noqa: F401
    from sindit.api import health_endpoints  # noqa: F401
    from sindit.api import kg_endpoints  # noqa: F401
    from sindit.api import kg_relationship_endpoints  # noqa: F401
    from sindit.api import metamodel_endpoints  # noqa: F401
    from sindit.api import vault_endpoints  # noqa: F401
    from sindit.api import workspace_endpoints  # noqa: F401

    logger.info("Starting SINDIT")

    # Run fast API
    logger.info("Running FastAPI...")
    config = uvicorn.Config(
        "sindit.api.api:app",
        host=get_environment_variable("FAST_API_HOST"),
        port=get_environment_variable_int("FAST_API_PORT"),
        workers=1,
        access_log=True,
        # The app reads proxy headers only from TRUSTED_PROXIES (BE-70);
        # uvicorn's own (FORWARDED_ALLOW_IPS, default 127.0.0.1) stays off.
        proxy_headers=False,
    )
    run_server(Server(config))


class Server(uvicorn.Server):
    """uvicorn's server, which tells the open responses when it begins to shut
    down (``api/shutdown.py``, B11.2): it waits for them to end before the
    app's shutdown handlers run, and a stream would otherwise never end.

    It also drops the connections of streams that ended during the shutdown
    (``StreamUntilShutdown``, cut or finished) while their buffered data are
    not taken (a client that stopped reading): uvicorn closes them, and a
    closed connection waits until its data are sent, so it would still hold
    the shutdown. Other connections, and those whose data are being taken,
    are left alone.
    """

    # Seconds between two looks at the closing connections.
    STALL_CHECK_INTERVAL = 1.0

    async def shutdown(self, sockets=None) -> None:
        from sindit.api import shutdown

        shutdown.begin()
        dropping = asyncio.ensure_future(self._drop_stalled_connections())
        try:
            await super().shutdown(sockets=sockets)
        finally:
            dropping.cancel()

    async def _drop_stalled_connections(self) -> None:
        from sindit.api import shutdown

        buffered = {}
        while True:
            await asyncio.sleep(self.STALL_CHECK_INTERVAL)
            for connection in list(self.server_state.connections):
                transport = getattr(connection, "transport", None)
                if (
                    transport is None
                    or not transport.is_closing()
                    or not shutdown.ended_at_shutdown(
                        transport.get_extra_info("peername")
                    )
                ):
                    continue
                size = transport.get_write_buffer_size()
                if size and buffered.get(connection) == size:
                    transport.abort()
                buffered[connection] = size


def run_server(server: "uvicorn.Server") -> None:
    """Serve until stopped, as ``uvicorn.run`` does for one worker: Ctrl+C
    ends it quietly; exit status 3 if the server did not start."""
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(STARTUP_FAILURE)


if __name__ == "__main__":
    load_checkout_settings()
    serve()
