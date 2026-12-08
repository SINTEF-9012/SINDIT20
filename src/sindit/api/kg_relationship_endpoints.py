from typing import List
from fastapi import Body, HTTPException, Depends
from pydantic import TypeAdapter, ValidationError
from rdflib import URIRef
from sindit.initialize_kg_connectors import sindit_kg_connector
from sindit.api.authentication_endpoints import (
    RequestWorkspace,
    User,
    get_current_active_user,
    get_request_workspace,
)
from sindit.api.workspace_writes import one_write_per_workspace
from sindit.knowledge_graph.sparql_values import InvalidSparqlValue

from sindit.knowledge_graph.relationship_model import (
    RelationshipUnion,
    RelationshipURIClassMapping,
)


from sindit.api.api import app
from sindit.api.errors import api_error

_relationship_adapter = TypeAdapter(RelationshipUnion)


@app.get("/kg/relationship_types", tags=["Knowledge Graph"])
def get_all_relationship_types(
    current_user: User = Depends(get_current_active_user),
) -> list:
    """
    Get all relationship types.
    """
    try:
        return sindit_kg_connector.get_all_relationship_types()
    except Exception as e:
        raise api_error(e, "getting relationship types")


@app.post("/kg/relationship", tags=["Knowledge Graph"])
@one_write_per_workspace
def create_relationship(
    data: dict = Body(...),
    workspace: RequestWorkspace = Depends(get_request_workspace),
):
    """
    Create a relationship between two assets.
    """
    try:
        relationship = _relationship_adapter.validate_python(data)
    except ValidationError as e:
        # The body's fields and why, not the values sent (BE-32).
        raise HTTPException(
            status_code=422,
            detail=e.errors(
                include_url=False, include_input=False, include_context=False
            ),
        ) from None
    try:
        result = workspace.kg.save_node(relationship)
        return {"result": result}
    except Exception as e:
        raise api_error(e, f"creating relationship {data.get('uri')}")


@app.get(
    "/kg/relationship_by_node",
    tags=["Knowledge Graph"],
    response_model_exclude_none=True,
    response_model=List[RelationshipUnion],
)
def get_relationship_by_node(
    node_uri: str, workspace: RequestWorkspace = Depends(get_request_workspace)
):
    """
    Get a relationship by URI of either the source or target node.
    This will return all relationships that are connected to the node.
    """
    try:
        return workspace.kg.get_relationships_by_node(node_uri)
    except Exception as e:
        raise api_error(e, "getting relationship by URI")


@app.get(
    "/kg/relationship",
    tags=["Knowledge Graph"],
    response_model_exclude_none=True,
    response_model=List[RelationshipUnion],
)
def get_all_relationships(
    workspace: RequestWorkspace = Depends(get_request_workspace),
    skip: int = 0,
    limit: int = 10,
) -> list:
    """
    Get all relationships.
    """
    try:
        return workspace.kg.get_all_relationships(skip=skip, limit=limit)
    except Exception as e:
        raise api_error(e, "getting all relationships")


@app.delete("/kg/relationship", tags=["Knowledge Graph"])
@one_write_per_workspace
def delete_relationship(
    relationship_uri: str,
    workspace: RequestWorkspace = Depends(get_request_workspace),
) -> dict:
    """
    Delete a relationship from the knowledge graph by its URI.

    Only relationships are deleted here (BE-34): a URI with no class in the
    workspace answers 404, a node of another class 422 (delete it with
    `DELETE /kg/node`, which also stops its connectors and unpublishes it).
    A relationship has no runtime and is not published, so deleting its
    triples and the triples that refer to it is all there is to clean up;
    the other triples of nodes that refer to it stay.
    """
    try:
        classes = workspace.kg.stored_classes(relationship_uri)
    except InvalidSparqlValue:
        raise HTTPException(status_code=422, detail="Invalid relationship URI")
    except Exception as e:
        raise api_error(e, f"reading the class of {relationship_uri}")
    if not classes:
        raise HTTPException(status_code=404, detail="Relationship not found")
    if any(URIRef(c) not in RelationshipURIClassMapping for c in classes):
        raise HTTPException(
            status_code=422,
            detail="Not a relationship; delete other nodes with DELETE /kg/node",
        )
    try:
        result = workspace.kg.delete_relationship(
            relationship_uri, RelationshipURIClassMapping
        )
        return {"result": result}
    except Exception as e:
        raise api_error(e, f"deleting relationship by URI {relationship_uri}")
