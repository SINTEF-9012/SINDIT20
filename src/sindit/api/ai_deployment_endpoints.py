"""FastAPI endpoints for AI model deployment metadata.

These endpoints let clients register and query AI model deployment metadata
in the SINDIT knowledge graph (see
``sindit.knowledge_graph.ai_deployment_model``). SINDIT acts as a semantic
control plane: it persists the metadata in GraphDB but does not serve or run
the models.

Importing this module also imports the AI deployment model module, which
registers the AI deployment classes into ``NodeURIClassMapping``. As a result
the generic ``/kg/*`` endpoints (get by URI, delete, advanced search, patch)
work on AI deployment nodes as well; the routes here add a typed,
deployment-centric surface for the most common operations.
"""

from fastapi import Depends, HTTPException
from rdflib import URIRef

from sindit.ai_inference.setup_ai_inference import update_deployment_invoker
from sindit.api.api import app
from sindit.api.errors import NOT_FOUND, api_error
from sindit.api.authentication_endpoints import (
    RequestWorkspace,
    get_request_workspace,
)
from sindit.api.paging import Depth, Limit
from sindit.api.workspace_writes import one_write_per_workspace
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.util.outbound import check_configured

# Depth 2 is enough to load the nested ModelInput / ModelOutput helpers
# in a single request; the model no longer has deeper nesting.
DEFAULT_AI_DEPLOYMENT_DEPTH = 2


@app.post("/ai_deployment/deployment", tags=["AI"])
@one_write_per_workspace
def create_ai_deployment(
    node: AIModelDeployment,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Create or save an AI model deployment node to the knowledge graph.

    Nested collections (storage, input/output, requirements, performance
    information, live monitoring) may be supplied inline; give nested nodes an
    explicit ``uri`` to keep them individually addressable in the graph.

    **Important**: All existing information related to this node will be
    completely removed before adding the new node.

    If you want to update a node without removing all its old information,
    use the `POST /kg/node` update endpoint instead.
    """
    try:
        # An endpoint the outbound policy refuses: 422, nothing saved (BE-69).
        check_configured(node.endpointUrl, url=True)
        result = workspace.kg.save_node(node)
        if result:
            # (Re)start the runtime invoker whenever the deployment is saved,
            # mirroring how POST /dataspace/management restarts its connector;
            # from the node as stored when it runs, so of two saves the later
            # one runs (B6.9); an unnamed (blank) node from the body.
            update_deployment_invoker(
                node,
                replace=True,
                username=workspace.user.username,
                kg_connector=workspace.kg,
                reload=isinstance(node.uri, URIRef),
            )
        return {"result": result}
    except Exception as e:
        raise api_error(e, "saving AI deployment node")


@app.get(
    "/ai_deployment/deployment",
    tags=["AI"],
    response_model_exclude_none=True,
    response_model=AIModelDeployment,
    summary="Get AI Deployment",
)
def get_ai_deployment(
    node_uri: str,
    depth: Depth = DEFAULT_AI_DEPLOYMENT_DEPTH,
    workspace: RequestWorkspace = Depends(get_request_workspace),
):
    """
    Get an AI model deployment node from the knowledge graph by its URI.

    The default `depth` is high enough to return the nested deployment
    collections (storage, performance information, live monitoring, ...) in a
    single request.
    """
    try:
        node = workspace.kg.load_node_by_uri(node_uri, depth=depth)
    except Exception as e:
        raise api_error(e, "getting AI deployment node")
    if not isinstance(node, AIModelDeployment):
        # Another class would fail the response model with a 500 (BE-32).
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return node


@app.get(
    "/ai_deployment/deployments",
    tags=["AI"],
    response_model_exclude_none=True,
    response_model=list[AIModelDeployment],
    summary="Get all AI Deployments",
)
def get_all_ai_deployments(
    depth: Depth = DEFAULT_AI_DEPLOYMENT_DEPTH,
    skip: int = 0,
    limit: Limit = 10,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> list:
    """
    Get all AI model deployment nodes from the knowledge graph (paginated).
    """
    try:
        return workspace.kg.load_nodes_by_class(
            str(AIModelDeployment.CLASS_URI),
            depth=depth,
            skip=skip,
            limit=limit,
        )
    except Exception as e:
        raise api_error(e, "getting AI deployment nodes")
