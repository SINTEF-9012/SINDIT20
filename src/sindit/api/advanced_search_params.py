"""Request parameters of GET /kg/advanced_search_node that need their own
dependency (kept apart from kg_endpoints so they can be tested without the
knowledge graph)."""

from fastapi import HTTPException, Query

from sindit.knowledge_graph.sparql_values import SearchOperator

FILTERING_CONDITION_GONE = (
    "filtering_condition is no longer supported; use attribute_value with "
    "operator (one of: " + ", ".join(op.value for op in SearchOperator) + ")"
)


async def reject_filtering_condition(
    filtering_condition: str = Query(
        None,
        deprecated=True,
        description="No longer supported (422); use attribute_value and operator.",
    ),
):
    """Answer the removed free-form condition with 422 and a pointer to its
    replacement.

    As a dependency it runs before FastAPI checks the route's own query
    parameters, so a legacy request without ``attribute_value`` gets this
    message, not a generic "field required". It is ``async`` so FastAPI runs
    it on the event loop, without a thread hop between authentication (which
    sets the workspace graph) and the search.
    """
    if filtering_condition is not None:
        raise HTTPException(status_code=422, detail=FILTERING_CONDITION_GONE)
