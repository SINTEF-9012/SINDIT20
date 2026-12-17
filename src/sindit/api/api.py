import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import fastapi

from sindit.api import shutdown
from sindit.api.errors import install_error_handlers
from sindit.api.network_access import install_from_environment
from sindit.util.environment_and_configuration import (
    ConfigGroups,
    get_configuration,
    get_environment_variable_bool,
)
from sindit.util.log import install_access_log_filter
from sindit.util.outbound import configure_from_environment

description = """This is the API for the SINDIT project.
It provides access to the knowledge graph and the data stored in it."""

tags_metadata = [
    {
        "name": "Knowledge Graph",
        "description": "Operations related to the knowledge graph",
    },
    {
        "name": "Connection",
        "description": "Operations related to the connections and properties",
    },
    {
        "name": "AI",
        "description": (
            "Operations related to AI model deployment metadata"
            " and inference via external prediction APIs"
        ),
    },
    {
        "name": "Dataspace",
        "description": "Operations related to the dataspace",
    },
    {
        "name": "Workspace",
        "description": "Operations related to the workspace",
    },
    {
        "name": "Vault",
        "description": "Operations related to the secret vault and authentication",
    },
    {
        "name": "Metamodel",
        "description": "Operations related to the metamodel (e.g., units, semantics)",
    },
]


def get_version_from_pyproject():
    """Read version from pyproject.toml file."""
    try:
        # Get the path to pyproject.toml
        current_file = Path(__file__)

        # Check if running in Docker environment
        is_docker = get_environment_variable_bool(
            "DOCKER_ENV", optional=True, default="False"
        )

        if is_docker:
            # In Docker: /app/sindit/api/api.py -> /app/pyproject.toml
            project_root = current_file.parent.parent.parent
        else:
            # Local: .../src/sindit/api/api.py -> .../pyproject.toml
            project_root = current_file.parent.parent.parent.parent

        pyproject_path = project_root / "pyproject.toml"

        if pyproject_path.exists():
            with open(pyproject_path, "rb") as f:
                pyproject_data = tomllib.load(f)
                return pyproject_data.get("project", {}).get("version", "unknown")
    except Exception as e:
        print(f"Failed to read version from pyproject.toml: {e}")

    # The installed package (the command sindit) has no pyproject.toml.
    try:
        return version("sindit")
    except PackageNotFoundError:
        pass

    # Fallback to configuration
    return get_configuration(ConfigGroups.GENERIC, "sindit_version")


api_version = get_version_from_pyproject()

app = fastapi.FastAPI(
    title="SINDIT API",
    description=description,
    version=api_version,
    openapi_tags=tags_metadata,
    license_info={"name": "MIT", "url": "https://opensource.org/licenses/MIT"},
    # FastAPI's built-in OpenTelemetry stays off, as before the upgrade (BE-67).
    telemetry={
        "tracing": False,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
        "auto_configure": False,
    },
)

# Known errors a route does not catch answer with their status and a fixed
# message (BE-32).
install_error_handlers(app)

# Proxy headers are read only from TRUSTED_PROXIES, and CORS allows only
# CORS_ALLOWED_ORIGINS; both default to none (BE-70). Added after the error
# handlers, so error answers get CORS headers too.
install_from_environment(app)

# A server started again in the same process (tests) serves streams again;
# run_sindit.serve marks the shutdown when uvicorn begins it (B11.2).
app.router.add_event_handler("startup", shutdown.reset)

# The peer address of each request, before proxy headers replace it, for the
# shutdown to drop the connections of stalled streams it cut (B11.2). Added
# last, so it is the outermost middleware.
app.add_middleware(shutdown.KeepPeer)

# uvicorn's access log keeps the path, without the query string (B8.4); set
# here too, so it holds however this app is served.
install_access_log_filter()

# Where connections, AI deployments and dataspaces may connect: public
# addresses and OUTBOUND_ALLOWED_NETWORKS (BE-69). A malformed value stops
# the start.
configure_from_environment()
