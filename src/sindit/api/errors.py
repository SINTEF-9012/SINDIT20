"""Error answers of the API (BE-32).

A route that fails answers with the status of what went wrong and a fixed
message. The exception's text can quote GraphDB, a connection string or a
value the caller sent: the log has the exception types and where they were
raised (frames at DEBUG), never the texts. ``api_error`` builds the answer
for an exception a route caught; ``install_error_handlers`` gives the same
answers for the exceptions a route or dependency does not catch.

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
import traceback
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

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


def _summary(error: BaseException) -> str:
    """What the log says about ``error``: the types of its chain and where
    the innermost one was raised, not their texts (they can quote values a
    caller sent, a password in a connection string say)."""
    chain = list(_causes(error))
    summary = " <- ".join(type(e).__name__ for e in chain)
    frames = traceback.extract_tb(chain[-1].__traceback__)
    if frames:
        last = frames[-1]
        summary += f" at {Path(last.filename).name}:{last.lineno} in {last.name}"
    return summary


def _frames(error: BaseException) -> str:
    """The traceback frames of ``error``'s chain (file, line, function and
    source line), each under its exception's type, without the texts."""
    parts = []
    for cause in _causes(error):
        frames = traceback.format_list(traceback.extract_tb(cause.__traceback__))
        parts.append(type(cause).__name__ + ":\n" + "".join(frames))
    return "".join(parts)


def api_error(error: BaseException, action: str) -> HTTPException:
    """The answer to a request whose ``action`` (for the log, e.g. "loading
    a node") raised ``error``. An ``HTTPException`` is returned as it is.

    The log has the action (a fixed label), the status and the exception
    types (where the innermost was raised); at DEBUG also their tracebacks'
    frames. Never the exception texts: they can quote what the caller sent.
    """
    if isinstance(error, HTTPException):
        return error
    found = _mapped(error)
    if found is None:
        status, detail, level = 500, INTERNAL_ERROR, logging.ERROR
    else:
        cause, status, detail, level = found
        detail = _detail(cause, status, detail)
    logger.log(level, "Error %s (%d): %s", action, status, _summary(error))
    logger.debug("Error %s, where:\n%s", action, _frames(error))
    return HTTPException(status_code=status, detail=detail)


class _ErrorAnswers:
    """ASGI middleware: an exception no route or dependency caught is
    answered as ``api_error`` does (JSON ``detail``), not with a plain text
    500 or re-raised with its text into the server log. An error after the
    answer started (a stream) is left to the server."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def sending(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, sending)
        except Exception as error:
            if started:
                raise
            # A fixed label: the path can hold what the caller sent.
            answer = api_error(error, "handling an HTTP request")
            response = JSONResponse(
                {"detail": answer.detail},
                status_code=answer.status_code,
                headers=answer.headers,
            )
            await response(scope, receive, send)


def install_error_handlers(app: FastAPI) -> None:
    """Answer every exception no route caught as ``api_error`` does, for
    every route and dependency. Call before adding the other middleware, so
    they (CORS) see these answers too."""
    app.add_middleware(_ErrorAnswers)
