"""Create routes only create (X-01, decision 3).

A create route (``POST /kg/asset``, ``/kg/connection``, the property routes,
``/dataspace/management`` ...) answers 409 when a node is stored under the
URI it would write, and saves nothing; with ``overwrite=true`` it replaces
the stored node, as every create route did before. The check and the write
run under the workspace's write lock (``one_write_per_workspace``), so of two
requests creating one URI only the first succeeds."""

from typing import Annotated

from fastapi import HTTPException, Query

from sindit.knowledge_graph.kg_connector import NodeExists

# The query parameter of every create route.
Overwrite = Annotated[
    bool,
    Query(
        description=(
            "Replace a node stored under the URI. Without it, a request for "
            "a URI that exists is refused with 409 and nothing is saved."
        )
    ),
]


def node_exists_error(error: NodeExists) -> HTTPException:
    """The 409 answer of a create route; ``detail`` names the URIs and what
    the caller can do."""
    if error.replaceable:
        advice = "Send overwrite=true to replace it."
    else:
        advice = "It is a node of another class: choose another URI."
    return HTTPException(status_code=409, detail=f"{error}. {advice}")
