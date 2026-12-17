from sindit.util.environment_and_configuration import (  # noqa: E402
    get_environment_variable,
    get_environment_variable_bool,
    get_environment_variable_int,
)
from sindit.util.log import logger  # noqa: E402

# if not running in docker, load environment variables from dev .env file
if not get_environment_variable_bool("DOCKER_ENV", optional=True, default=False):
    import os

    from dotenv import load_dotenv

    _env_path = os.path.join(
        os.path.dirname(__file__),
        "environment_and_configuration/dev_environment_backend.env",
    )
    load_dotenv(_env_path)
    logger.setLevel(
        get_environment_variable("LOG_LEVEL", optional=True, default="INFO")
    )
    logger.info("Loading environment variables from dev_environment_backend.env")

else:
    logger.setLevel(
        get_environment_variable("LOG_LEVEL", optional=True, default="INFO")
    )
    logger.info("Running in Docker, using environment variables from Dockerfile")

if __name__ == "__main__":
    # Before the API modules are imported, as when importing connected:
    # waits for GraphDB, stops on a permanent configuration error (BE-76).
    from sindit.initialize_kg_connectors import connect_at_startup

    connect_at_startup()

    # Then, with HashiCorp Vault, waits until it is unsealed: the startup
    # reads secrets (B9.8b).
    from sindit.initialize_vault import wait_for_vault_at_startup

    wait_for_vault_at_startup()

import uvicorn  # noqa: E402

from sindit.api import ai_deployment_endpoints  # noqa: F401, E402
from sindit.api import ai_inference_endpoints  # noqa: F401, E402
from sindit.api import authentication_endpoints  # noqa: F401, E402
from sindit.api import connection_endpoints  # noqa: F401, E402
from sindit.api import dataspace_endpoints  # noqa: F401, E402
from sindit.api import health_endpoints  # noqa: F401, E402
from sindit.api import kg_endpoints  # noqa: F401, E402
from sindit.api import kg_relationship_endpoints  # noqa: F401, E402
from sindit.api import metamodel_endpoints  # noqa: F401, E402
from sindit.api import vault_endpoints  # noqa: F401, E402
from sindit.api import workspace_endpoints  # noqa: F401, E402

if __name__ == "__main__":
    logger.info("Starting SINDIT")

    # Run fast API
    logger.info("Running FastAPI...")
    uvicorn.run(
        "sindit.api.api:app",
        host=get_environment_variable("FAST_API_HOST"),
        port=get_environment_variable_int("FAST_API_PORT"),
        workers=1,
        access_log=True,
        # The app reads proxy headers only from TRUSTED_PROXIES (BE-70);
        # uvicorn's own (FORWARDED_ALLOW_IPS, default 127.0.0.1) stays off.
        proxy_headers=False,
    )
