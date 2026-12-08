"""Error answers of the API (BE-32).

A route that fails answers with the status of what went wrong and a fixed
message; the exception (its text can quote GraphDB, a connection string or a
stored value) goes to the log only. ``api_error`` builds the answer for an
exception a route caught; ``install_error_handlers`` gives the same answers
for the known exceptions a route or dependency does not catch.

=================================  ======  ===================================
Exception (or its cause)           Status  Detail
=================================  ======  ===================================
``NodeExists``                     409     the URIs, what to do (create-only)
``EDCAssetOwnedElsewhere``         409     ``OWNED_ELSEWHERE``
``InvalidNode``                    422     the fields that are not valid
``InvalidSparqlValue``             422     ``INVALID_VALUE``
``NodeNotFound``                   404     ``NOT_FOUND``
``UnknownNodeClass``               404     ``NOT_FOUND``
``GraphDBTimeoutError``            504     ``KG_TIMEOUT``
``GraphDBQueryError``              503     ``KG_UNAVAILABLE``
``EDCManagementClientError``       502     ``EDC_ERROR``
``requests.RequestException``      503     ``SERVICE_UNAVAILABLE``
anything else                      500     ``INTERNAL_ERROR``
=================================  ======  ===================================

The cause is followed: the KG connector wraps errors in a plain
``Exception`` raised while handling them, so a GraphDB outage under such a
wrapper still answers 503, not 500.
"""

import logging

import requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler

from sindit.api.create_only import node_exists_error
from sindit.common.semantic_knowledge_graph.rdf_model import UnknownNodeClass
from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
    GraphDBQueryError,
    GraphDBTimeoutError,
)
from sindit.dataspace.edc_client import (
    EDCAssetOwnedElsewhere,
    EDCManagementClientError,
)
from sindit.knowledge_graph.kg_connector import InvalidNode, NodeExists, NodeNotFound
from sindit.knowledge_graph.sparql_values import InvalidSparqlValue
from sindit.util.log import logger

NOT_FOUND = "Not found"
INVALID_VALUE = "Invalid URI or value"
KG_TIMEOUT = "The knowledge graph did not answer in time"
KG_UNAVAILABLE = "The knowledge graph is not available"
OWNED_ELSEWHERE = "Published by another dataspace or workspace"
EDC_ERROR = "The dataspace connector (EDC) answered with an error"
SERVICE_UNAVAILABLE = "A service the backend uses is not available"
INTERNAL_ERROR = "Internal server error"

# (exception class, status, detail, log level), most specific first. Detail
# None: built from the exception (its text is made for the client).
_MAPPED = (
    (NodeExists, 409, None, logging.INFO),
    (EDCAssetOwnedElsewhere, 409, OWNED_ELSEWHERE, logging.WARNING),
    (InvalidNode, 422, None, logging.INFO),
    (InvalidSparqlValue, 422, INVALID_VALUE, logging.INFO),
    (NodeNotFound, 404, NOT_FOUND, logging.INFO),
    (UnknownNodeClass, 404, NOT_FOUND, logging.INFO),
    (GraphDBTimeoutError, 504, KG_TIMEOUT, logging.ERROR),
    (GraphDBQueryError, 503, KG_UNAVAILABLE, logging.ERROR),
    (EDCManagementClientError, 502, EDC_ERROR, logging.ERROR),
    (requests.RequestException, 503, SERVICE_UNAVAILABLE, logging.ERROR),
)

# Causes followed at most (a loop of causes ends there too).
_MAX_CAUSES = 8


def _causes(error: BaseException):
    """``error`` and the exceptions it was raised from or while handling,
    outermost first; not past ``raise ... from None``."""
    for _ in range(_MAX_CAUSES):
        if error is None:
            return
        yield error
        if error.__cause__ is not None:
            error = error.__cause__
        elif error.__suppress_context__:
            return
        else:
            error = error.__context__


def _mapped(error: BaseException):
    for cause in _causes(error):
        for kind, status, detail, level in _MAPPED:
            if isinstance(cause, kind):
                return cause, status, detail, level
    return None


def _detail(cause: BaseException, status: int, detail):
    if detail is not None:
        return detail
    if isinstance(cause, NodeExists):
        return node_exists_error(cause).detail
    return cause.errors  # InvalidNode


def api_error(
    error: BaseException, action: str, log_text: bool = True
) -> HTTPException:
    """The answer to a request whose ``action`` (for the log, e.g. "loading
    a node") raised ``error``. An ``HTTPException`` is returned as it is.
    With ``log_text`` false only the error's type is logged (its text may
    quote what the caller sent, a secret path say)."""
    if isinstance(error, HTTPException):
        return error
    found = _mapped(error)
    if found is None:
        if log_text:
            logger.error("Error %s", action, exc_info=error)
        else:
            logger.error("Error %s (%s)", action, type(error).__name__)
        return HTTPException(status_code=500, detail=INTERNAL_ERROR)
    cause, status, detail, level = found
    text = error if log_text else type(error).__name__
    logger.log(level, "Error %s (%d): %s", action, status, text)
    return HTTPException(status_code=status, detail=_detail(cause, status, detail))


def install_error_handlers(app: FastAPI) -> None:
    """Answer the exceptions of ``_MAPPED`` that no route caught as
    ``api_error`` does, for every route and dependency."""

    async def handler(request: Request, error: Exception):
        return await http_exception_handler(
            request, api_error(error, f"in {request.method} {request.url.path}")
        )

    for kind, *_ in _MAPPED:
        app.add_exception_handler(kind, handler)
