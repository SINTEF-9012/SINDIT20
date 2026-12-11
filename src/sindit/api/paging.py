"""The ``limit`` and ``depth`` of the paged list routes (B6.7, B6.11,
decisions 36 and 37).

``/kg/nodes``, ``/kg/nodes_by_type``, ``/kg/advanced_search_node``,
``/kg/relationship``, the AI lists and ``/dataspace`` page with ``skip`` and
``limit``. A ``limit`` above ``MAX_LIMIT`` is refused with FastAPI's 422
(not capped), so a page lists at most ``MAX_LIMIT`` items; the nodes they
link to are loaded besides, up to the request's ``depth``, which is at most
``MAX_DEPTH`` (larger: 422) on those routes, ``GET /kg/node`` and the AI
single-node routes (B6.12)."""

from typing import Annotated

from fastapi import Query

MAX_LIMIT = 1000

# The query parameter of every paged list route.
Limit = Annotated[
    int,
    Query(
        le=MAX_LIMIT,
        description=(
            f"Items per page, at most {MAX_LIMIT}; a larger value is "
            "refused with 422."
        ),
    ),
]

MAX_DEPTH = 5

# The ``depth`` query parameter of the paged node lists, ``GET /kg/node`` and
# the AI single-node GETs; each route keeps its own default.
Depth = Annotated[
    int,
    Query(
        le=MAX_DEPTH,
        description=(
            f"Levels of linked nodes loaded with each node, at most {MAX_DEPTH}; "
            "a larger value is refused with 422."
        ),
    ),
]
