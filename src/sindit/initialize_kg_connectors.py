import logging

from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
    DEFAULT_GRAPHDB_TIMEOUT,
    GraphDBConfigurationError,
    GraphDBPersistenceService,
    GraphDBUnavailableError,
)
from sindit.common.semantic_knowledge_graph.SemanticKGPersistenceService import (
    SemanticKGPersistenceService,
)
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util.environment_and_configuration import (
    get_environment_variable,
)
from sindit.util.log import log_error, logger

logger.info("Initializing kg connector from environment variables...")

kg_service: SemanticKGPersistenceService = GraphDBPersistenceService(
    get_environment_variable("GRAPHDB_HOST"),
    get_environment_variable("GRAPHDB_PORT"),
    get_environment_variable("GRPAPHDB_REPOSITORY"),
    get_environment_variable("GRAPHDB_USERNAME"),
    get_environment_variable("GRAPHDB_PASSWORD"),
    timeout=float(
        get_environment_variable(
            "GRAPHDB_TIMEOUT", optional=True, default=DEFAULT_GRAPHDB_TIMEOUT
        )
    ),
)

sindit_kg_connector = SINDITKGConnector(kg_service)


def connect_at_startup(service: GraphDBPersistenceService | None = None) -> None:
    """Wait for GraphDB before the API starts (run_sindit.py). Stops the
    process (exit status 1) when GraphDB refuses the credentials or the
    repository, or does not answer in the allowed attempts (BE-76).
    Importing this module does not connect, so the API can be imported
    without GraphDB."""
    try:
        (service or kg_service).connect()
    except (GraphDBConfigurationError, GraphDBUnavailableError) as e:
        log_error("Startup stopped: GraphDB cannot be used", e, level=logging.CRITICAL)
        raise SystemExit(1) from None
