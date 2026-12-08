from pathlib import Path

import fastapi
import tomli
from fastapi.middleware.cors import CORSMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from sindit.api.errors import install_error_handlers

from sindit.util.environment_and_configuration import (
    ConfigGroups,
    get_configuration,
    get_environment_variable_bool,
)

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
                pyproject_data = tomli.load(f)
                return pyproject_data.get("project", {}).get("version", "unknown")
    except Exception as e:
        print(f"Failed to read version from pyproject.toml: {e}")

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

# Add ProxyHeadersMiddleware so FastAPI sees the correct scheme/host behind Traefik
# Otherwise, DELETE get into a https > http > https ping pong where auth header is lost
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")


# TODO: This should not be hardcoded
# TODO: For actual deployment, this needs to be set properly
origins = ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "PUT"],
    allow_headers=["*"],
)
