"""The ``limit`` of the paged list routes (B6.7, decision 36).

``/kg/nodes``, ``/kg/nodes_by_type``, ``/kg/advanced_search_node``,
``/kg/relationship``, the AI lists and ``/dataspace`` page with ``skip`` and
``limit``. A ``limit`` above ``MAX_LIMIT`` is refused with FastAPI's 422
(not capped), so a page lists at most ``MAX_LIMIT`` items; the nodes they
link to are loaded besides, up to the request's ``depth``."""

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
