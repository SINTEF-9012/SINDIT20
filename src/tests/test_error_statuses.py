"""Error answers carry a status and a fixed message, not internal text
(B4.1: BE-32, BE-33).

Before this change most routes caught every exception and answered 404 (reads,
deletes) or 500 (writes) with ``str(e)``: a GraphDB outage read as "not
found", with the database's text in the body; a node of another class saved
with ``overwrite=true`` was a 500; deleting a node while GraphDB refused the
update raised TypeError in the error path itself (``str + bytes``). With
Keycloak, every failure (also Keycloak being down) was a 401 with Keycloak's
text, so clients logged their users out during an outage.

The route tests reuse the in-memory API of test_workspace_isolation.py.
"""

import logging
import sys
import types

import pytest
import requests
from fastapi import HTTPException
from keycloak.exceptions import (
    KeycloakAuthenticationError,
    KeycloakConnectionError,
    KeycloakGetError,
    KeycloakPostError,
)

import tests.test_workspace_isolation as isolation
from sindit.api.errors import (
    INTERNAL_ERROR,
    KG_TIMEOUT,
    KG_UNAVAILABLE,
    NOT_FOUND,
    api_error,
)
from sindit.authentication.keycloak import UNAVAILABLE, KeycloakAuthService
from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
    GraphDBPersistenceService,
    GraphDBQueryError,
    GraphDBTimeoutError,
)
from sindit.knowledge_graph.graph_model import Connection
from sindit.knowledge_graph.kg_connector import (
    NodeExists,
    NodeNotFound,
    SINDITKGConnector,
)
from sindit.knowledge_graph.sparql_values import InvalidSparqlValue

# The in-memory API of test_workspace_isolation.py (module-scoped there too).
api = isolation.api
fresh = isolation.fresh
seeded = isolation.seeded
_auth = isolation._auth
NODE, NEW, EX = isolation.NODE, isolation.NEW, isolation.EX

# Text that must never reach a client.
INTERNAL = "jdbc://graphdb-admin:hunter2@10.0.0.7 internal detail"


# --------------------------------------------------------------- mapping


def _wrapped(error):
    """``error`` under the plain ``Exception`` the KG connector raises
    while handling it."""
    try:
        raise error
    except Exception as e:
        try:
            raise Exception(f"Failed to load the node. Reason: {e}")
        except Exception as wrapper:
            return wrapper


@pytest.mark.parametrize(
    "error, status, detail",
    [
        (NodeNotFound(INTERNAL), 404, NOT_FOUND),
        (InvalidSparqlValue(INTERNAL), 422, "Invalid URI or value"),
        (GraphDBQueryError(INTERNAL), 503, KG_UNAVAILABLE),
        (GraphDBTimeoutError(INTERNAL), 504, KG_TIMEOUT),
        (requests.ConnectionError(INTERNAL), 503, None),
        (RuntimeError(INTERNAL), 500, INTERNAL_ERROR),
        (TypeError(INTERNAL), 500, INTERNAL_ERROR),
    ],
)
@pytest.mark.parametrize("wrap", [False, True], ids=["raised", "wrapped"])
def test_errors_map_to_a_status_without_their_text(error, status, detail, wrap):
    answer = api_error(_wrapped(error) if wrap else error, "testing")

    assert answer.status_code == status
    assert "hunter2" not in str(answer.detail)
    if detail is not None:
        assert answer.detail == detail


def _logged(caplog, level):
    """The records at ``level`` and above, formatted with their tracebacks."""
    handler = logging.Handler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    return "\n".join(handler.format(r) for r in caplog.records if r.levelno >= level)


@pytest.mark.parametrize(
    "error", [RuntimeError(INTERNAL), _wrapped(GraphDBQueryError(INTERNAL))]
)
def test_the_log_names_the_error_but_not_its_text(caplog, error):
    """Review of !41: the log had the exception text (or traceback), which
    can quote what the caller sent. Now the action, status and types, and
    at DEBUG the frames; never the text."""
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        api_error(error, "loading a node")

    logged = _logged(caplog, logging.INFO)
    assert "loading a node" in logged
    assert type(error).__name__ in logged
    assert "hunter2" not in _logged(caplog, logging.DEBUG)
    assert "Error loading a node, where:" in _logged(caplog, logging.DEBUG)


@pytest.mark.parametrize(
    "body",
    [
        {"uri": NODE, "assetProperties": INTERNAL},
        {"uri": {"password": INTERNAL}, "label": "x"},
    ],
)
def test_invalid_values_are_not_quoted(seeded, caplog, body):
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        response = seeded.client.post(
            "/kg/node", json=body, headers=_auth(seeded, "alice")
        )

    assert response.status_code == 422, response.text
    assert "hunter2" not in response.text + _logged(caplog, logging.DEBUG)


def test_a_cause_suppressed_with_from_none_is_not_followed():
    try:
        try:
            raise GraphDBQueryError(INTERNAL)
        except GraphDBQueryError:
            raise RuntimeError("something else") from None
    except RuntimeError as e:
        answer = api_error(e, "testing")

    assert answer.status_code == 500


def test_an_http_exception_is_kept_and_node_exists_is_409():
    kept = HTTPException(status_code=418, detail="teapot")
    assert api_error(kept, "testing") is kept

    answer = api_error(NodeExists([NODE], replaceable=False), "testing")
    assert answer.status_code == 409
    assert NODE in answer.detail


# --------------------------------------------------------------- routes


def _get(api, path, **params):
    return api.client.get(path, params=params, headers=_auth(api, "alice"))


def _graphdb_fails(api, monkeypatch, error, method="graph_query"):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(api.kg_service, method, fail)


def test_an_unknown_node_is_404(seeded):
    response = _get(seeded, "/kg/node", node_uri=NEW)

    assert response.status_code == 404, response.text
    assert response.json() == {"detail": NOT_FOUND}


@pytest.mark.parametrize(
    "path, params",
    [
        ("/kg/node", {"node_uri": "not a uri>"}),
        ("/kg/nodes_by_type", {"type_uri": "not a uri>"}),
        ("/connection/refresh", {"connection_uri": "not a uri>"}),
        ("/ai_inference/property", {"node_uri": "not a uri>"}),
    ],
)
def test_an_invalid_uri_is_422(seeded, path, params):
    """It was 404 (reads) or answered as a missing node (refresh)."""
    if path.endswith("/refresh"):
        response = seeded.client.post(
            path, params=params, headers=_auth(seeded, "alice")
        )
    else:
        response = _get(seeded, path, **params)

    assert response.status_code == 422, response.text


@pytest.mark.parametrize(
    "error, status", [(GraphDBQueryError, 503), (GraphDBTimeoutError, 504)]
)
@pytest.mark.parametrize(
    "path, params",
    [
        ("/kg/node", {"node_uri": NODE}),
        ("/kg/nodes", {}),
        ("/kg/node_types", {}),
        ("/kg/relationship", {}),
        ("/ai_deployment/deployments", {}),
    ],
)
def test_graphdb_failures_are_503_or_504_without_text(
    seeded, monkeypatch, path, params, error, status
):
    """A GraphDB outage answered 404 "not found" with its text (BE-32)."""
    _graphdb_fails(seeded, monkeypatch, error(INTERNAL))

    response = _get(seeded, path, **params)

    assert response.status_code == status, response.text
    assert "hunter2" not in response.text


def test_a_delete_graphdb_refuses_is_503(seeded, monkeypatch):
    """The delete's error path itself raised TypeError, answered as 404."""
    _graphdb_fails(
        seeded, monkeypatch, GraphDBQueryError(INTERNAL), method="graph_update"
    )

    response = seeded.client.delete(
        "/kg/node", params={"node_uri": NODE}, headers=_auth(seeded, "alice")
    )

    assert response.status_code == 503, response.text
    assert response.json() == {"detail": KG_UNAVAILABLE}


def test_an_unexpected_error_is_500_without_text(seeded, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError(INTERNAL)

    monkeypatch.setattr(SINDITKGConnector, "load_node_by_uri", broken)

    with caplog.at_level(logging.ERROR, logger="sindit"):
        response = _get(seeded, "/kg/node", node_uri=NODE)

    assert response.status_code == 500
    assert response.json() == {"detail": INTERNAL_ERROR}
    assert "RuntimeError" in _logged(caplog, logging.ERROR)


def test_replacing_a_node_of_another_class_is_409(seeded):
    """``overwrite=true`` over a node of another class was a 500."""
    response = seeded.client.post(
        "/kg/connection",
        params={"overwrite": "true"},
        json=Connection(uri=NODE, type="mqtt", host="broker").model_dump(
            mode="json", exclude_none=True
        ),
        headers=_auth(seeded, "alice"),
    )

    assert response.status_code == 409, response.text
    assert "another class" in response.json()["detail"]


def test_updating_an_unknown_node_is_404(seeded):
    response = seeded.client.post(
        "/kg/node",
        json={"uri": NEW, "label": "new"},
        headers=_auth(seeded, "alice"),
    )

    assert response.status_code == 404, response.text


def test_an_invalid_update_is_422_naming_the_field(seeded):
    response = seeded.client.post(
        "/kg/node",
        json={"uri": NODE, "assetProperties": INTERNAL},
        headers=_auth(seeded, "alice"),
    )

    assert response.status_code == 422, response.text
    assert "hunter2" not in response.text
    assert "assetProperties" in response.text


def test_an_update_without_a_uri_string_is_422(seeded):
    """``"uri": null`` reached RDFLib and answered 500 (review of !41)."""
    for uri in (None, 5, "not a uri>"):
        response = seeded.client.post(
            "/kg/node", json={"uri": uri, "label": "x"}, headers=_auth(seeded, "alice")
        )

        assert response.status_code == 422, response.text


def test_an_invalid_relationship_body_is_422(seeded):
    """Its validation error was an unexpected 500 (review of !41)."""
    response = seeded.client.post(
        "/kg/relationship",
        json={
            "uri": EX + "relationship",
            "relationshipSource": INTERNAL,
            "relationshipTarget": {"uri": NODE},
        },
        headers=_auth(seeded, "alice"),
    )

    assert response.status_code == 422, response.text
    assert "hunter2" not in response.text


def test_an_ai_deployment_lookup_of_another_node_is_404(seeded):
    """The asset failed the response model: 500 (review of !41)."""
    response = _get(seeded, "/ai_deployment/deployment", node_uri=NODE)

    assert response.status_code == 404, response.text


def test_invoking_a_node_that_is_no_inference_property_is_404(seeded):
    response = seeded.client.post(
        "/ai_inference/invoke",
        params={"property_uri": NODE},
        headers=_auth(seeded, "alice"),
    )

    assert response.status_code == 404, response.text


# --------------------------------------------------------------- GraphDB


def test_a_refused_graphdb_update_raises_without_its_body(monkeypatch):
    """GraphDB's error body is bytes: the delete's message (``str + bytes``)
    raised TypeError instead of an error the API can answer."""
    monkeypatch.setattr(GraphDBPersistenceService, "_connect", lambda self: None)
    service = GraphDBPersistenceService("localhost", "7200", "sindit")
    answer = requests.Response()
    answer.status_code = 500
    answer._content = INTERNAL.encode()
    monkeypatch.setattr(service, "_post", lambda *args, **kwargs: answer)
    kg = SINDITKGConnector(service).for_graph(EX + "workspace")

    with pytest.raises(GraphDBQueryError) as raised:
        kg.delete_node(NODE)

    assert "hunter2" not in str(raised.value)
    assert "HTTP 500" in str(raised.value)


@pytest.mark.parametrize(
    "result", [False, None, types.SimpleNamespace(ok=False, content=b"x")]
)
def test_a_delete_the_service_did_not_apply_is_an_error(result):
    """A persistence service that reports a failed update instead of raising
    (review of !41): the delete is not taken for done."""
    service = types.SimpleNamespace(graph_update=lambda query: result)
    kg = SINDITKGConnector(service).for_graph(EX + "workspace")

    with pytest.raises(GraphDBQueryError):
        kg.delete_node(NODE)
    with pytest.raises(GraphDBQueryError):
        kg.delete_relationship(NODE, [EX + "Relationship"])


def test_an_unanswered_graphdb_update_raises(monkeypatch):
    monkeypatch.setattr(GraphDBPersistenceService, "_connect", lambda self: None)
    service = GraphDBPersistenceService("localhost", "7200", "sindit")
    monkeypatch.setattr(service, "_post", lambda *args, **kwargs: None)

    with pytest.raises(GraphDBQueryError):
        service.graph_update("INSERT DATA {}")


# --------------------------------------------------------------- Keycloak


class FakeKeycloak:
    """Stands in for ``KeycloakOpenID``: raises ``error`` or answers."""

    def __init__(self, error=None, answer=None):
        self.error, self.answer = error, answer

    def _call(self, *args):
        if self.error is not None:
            raise self.error
        return self.answer

    token = userinfo = _call


def _keycloak(error=None, answer=None):
    service = object.__new__(KeycloakAuthService)
    fake = FakeKeycloak(error, answer)
    service._client = lambda: fake
    return service


OUTAGES = [
    KeycloakConnectionError(INTERNAL),
    KeycloakPostError(INTERNAL, response_code=502),
    KeycloakGetError(INTERNAL, response_code=503),
    requests.ConnectionError(INTERNAL),
]
REFUSALS = [
    KeycloakAuthenticationError(INTERNAL, response_code=401),
    KeycloakPostError(INTERNAL, response_code=400),
    KeycloakGetError(INTERNAL, response_code=403),
]


@pytest.mark.parametrize("error", OUTAGES, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("call", ["login", "token check"])
def test_keycloak_down_is_503(error, call):
    service = _keycloak(error)

    with pytest.raises(HTTPException) as raised:
        if call == "login":
            service.create_access_token("alice", "secret")
        else:
            service.verify_token("a-token")

    assert raised.value.status_code == 503
    assert raised.value.detail == UNAVAILABLE


@pytest.mark.parametrize("error", REFUSALS, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("call", ["login", "token check"])
def test_refused_credentials_are_a_generic_401(error, call, caplog):
    service = _keycloak(error)

    with caplog.at_level(logging.DEBUG, logger="sindit"):
        with pytest.raises(HTTPException) as raised:
            if call == "login":
                service.create_access_token("alice-the-user", "secret")
            else:
                service.verify_token("a-token")

    assert raised.value.status_code == 401
    assert "hunter2" not in raised.value.detail
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "alice-the-user" not in messages
    assert "hunter2" not in messages


@pytest.mark.parametrize(
    "answer",
    [
        {},
        None,
        {"email": "x"},
        {"preferred_username": ""},
        {"preferred_username": "  "},
        {"preferred_username": None},
    ],
)
def test_an_accepted_token_without_a_username_is_503(answer):
    """Keycloak accepted the token; its answer lacks the username: the
    server's configuration, not a reason to log out (review of !41)."""
    with pytest.raises(HTTPException) as raised:
        _keycloak(answer=answer).verify_token("a-token")

    assert raised.value.status_code == 503


@pytest.mark.parametrize("oauth_error", ["invalid_client", "unauthorized_client"])
@pytest.mark.parametrize("code", [400, 401])
def test_a_refused_backend_client_is_503(oauth_error, code):
    """Keycloak refused the backend's client credentials, not the user's."""
    error = KeycloakPostError(
        INTERNAL,
        response_code=code,
        response_body=('{"error": "%s"}' % oauth_error).encode(),
    )

    with pytest.raises(HTTPException) as raised:
        _keycloak(error).create_access_token("alice", "secret")

    assert raised.value.status_code == 503


def test_a_wrong_password_is_401():
    error = KeycloakAuthenticationError(
        INTERNAL, response_code=401, response_body=b'{"error": "invalid_grant"}'
    )

    with pytest.raises(HTTPException) as raised:
        _keycloak(error).create_access_token("alice", "wrong")

    assert raised.value.status_code == 401
    assert raised.value.detail == "Incorrect username or password"


def test_a_valid_token_gives_the_user():
    user = _keycloak(answer={"preferred_username": "alice"}).verify_token("t")

    assert user.username == "alice"


def test_a_route_answers_503_while_keycloak_is_down(fresh, monkeypatch):
    auth_endpoints = sys.modules["sindit.api.authentication_endpoints"]
    monkeypatch.setattr(
        auth_endpoints, "authService", _keycloak(KeycloakConnectionError(INTERNAL))
    )

    response = fresh.client.get("/kg/nodes", headers=_auth(fresh, "alice"))
    login = fresh.client.post("/token", data={"username": "a", "password": "b"})

    assert response.status_code == 503
    assert login.status_code == 503
    assert "hunter2" not in response.text + login.text


@pytest.mark.parametrize(
    "error, status, detail",
    [
        (GraphDBQueryError(INTERNAL), 503, KG_UNAVAILABLE),
        (_wrapped(GraphDBQueryError(INTERNAL)), 503, KG_UNAVAILABLE),
        (OSError(INTERNAL), 500, INTERNAL_ERROR),
    ],
)
def test_errors_no_route_caught_answer_json(fresh, monkeypatch, error, status, detail):
    """A dependency that raises answers with the error's status and a JSON
    ``detail``, also for an unknown error (it was a plain-text 500, review
    of !41)."""
    auth_endpoints = sys.modules["sindit.api.authentication_endpoints"]

    def down(*args, **kwargs):
        raise error

    monkeypatch.setattr(
        auth_endpoints,
        "workspaceService",
        types.SimpleNamespace(get_current_workspace=down),
    )

    response = fresh.client.get("/kg/nodes", headers=_auth(fresh, "alice"))

    assert response.status_code == status
    assert response.json() == {"detail": detail}


def test_the_middleware_logs_no_part_of_the_request(caplog):
    """The path of a request whose error no route caught went to the log
    (review of !41)."""
    import asyncio

    from sindit.api.errors import _ErrorAnswers

    async def failing_app(scope, receive, send):
        raise RuntimeError(INTERNAL)

    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b""}

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/kg/hunter2-in-the-path",
        "raw_path": b"/kg/hunter2-in-the-path",
        "query_string": b"",
        "headers": [],
    }
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        asyncio.run(_ErrorAnswers(failing_app)(scope, receive, send))

    assert sent[0]["status"] == 500
    assert "hunter2" not in _logged(caplog, logging.DEBUG)
