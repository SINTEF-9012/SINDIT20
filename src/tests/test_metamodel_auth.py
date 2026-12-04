"""The /metamodel routes require login (X-07, decision 2).

Before this fix all four routes answered anonymous requests.

Importing the API normally needs a reachable GraphDB (BE-76), so these tests
import the authentication and metamodel endpoints against a stand-in
``sindit.initialize_kg_connectors`` module: a real ``SINDITKGConnector`` whose
GraphDB service is replaced by a recorder. Authentication is the real in-memory
service with a temporary user file and workspace file. The API modules are
imported fresh for this test module and removed again afterwards.
"""

import importlib
import json
import secrets
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from passlib.context import CryptContext

import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.knowledge_graph.graph_model import KG_NS
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

USERNAME = "tester"
PASSWORD = "only-for-this-test"
UNIT_URI = "http://qudt.org/vocab/unit/M"

ROUTES = [
    ("/metamodel/search_unit", {"search_term": "metre"}),
    ("/metamodel/unit", {"uri": UNIT_URI}),
    ("/metamodel/get_all_units", {}),
    ("/metamodel/get_data_type", {}),
]

# Modules imported fresh here, and restored afterwards.
_FRESH = (
    "sindit.api.api",
    "sindit.api.authentication_endpoints",
    "sindit.api.metamodel_endpoints",
    "sindit.initialize_authentication",
    "sindit.initialize_kg_connectors",
)


class RecordingKGService:
    """Stands in for GraphDB: records each query and returns one unit row."""

    def __init__(self):
        self.queries = []

    def graph_query(self, query, accept):
        self.queries.append(query)
        return f'unit,symbol,prefName,code\n{UNIT_URI},m,"metre",MTR\n'


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("metamodel_auth")
    hashed = CryptContext(schemes=["bcrypt"], deprecated="auto").hash(PASSWORD)
    (tmp / "user.json").write_text(
        json.dumps({USERNAME: {"username": USERNAME, "hashed_password": hashed}})
    )

    kg_service = RecordingKGService()
    stand_in = types.ModuleType("sindit.initialize_kg_connectors")
    stand_in.sindit_kg_connector = SINDITKGConnector(kg_service)
    saved = {name: sys.modules.pop(name) for name in _FRESH if name in sys.modules}
    missing = object()
    saved_attrs = {}
    for name in _FRESH:
        parent, child = name.rsplit(".", 1)
        package = importlib.import_module(parent)
        saved_attrs[name] = getattr(package, child, missing)

    with pytest.MonkeyPatch.context() as mp:
        # Query files are read relative to the package directory.
        mp.chdir(Path(kg_connector_module.__file__).parents[1])
        mp.setenv("USE_KEYCLOAK", "False")
        mp.setenv("SECRET_KEY", secrets.token_hex(32))
        mp.setenv("USER_PATH", str(tmp / "user.json"))
        mp.setenv("WORKSPACE_PATH", str(tmp / "workspace.json"))
        mp.setenv("FSVAULT_PATH", str(tmp / "vault.properties"))
        sys.modules["sindit.initialize_kg_connectors"] = stand_in
        try:
            from sindit.api.api import app
            import sindit.api.authentication_endpoints as auth_endpoints
            import sindit.api.metamodel_endpoints  # noqa: F401  (registers routes)

            yield types.SimpleNamespace(
                app=app,
                client=TestClient(app),
                connector=stand_in.sindit_kg_connector,
                kg_service=kg_service,
                auth_endpoints=auth_endpoints,
            )
        finally:
            for name in _FRESH:
                sys.modules.pop(name, None)
            sys.modules.update(saved)
            # Imports also bind each module on its parent package; undo that too.
            for name, value in saved_attrs.items():
                parent, child = name.rsplit(".", 1)
                if value is missing:
                    if hasattr(sys.modules[parent], child):
                        delattr(sys.modules[parent], child)
                else:
                    setattr(sys.modules[parent], child, value)


@pytest.fixture(scope="module")
def token(api):
    response = api.client.post(
        "/token", data={"username": USERNAME, "password": PASSWORD}
    )
    assert response.status_code == 200
    return response.json()["access_token"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("path,params", ROUTES)
def test_route_without_token_is_rejected(api, path, params):
    response = api.client.get(path, params=params)
    assert response.status_code == 401


@pytest.mark.parametrize("path,params", ROUTES)
def test_route_with_invalid_token_is_rejected(api, path, params):
    response = api.client.get(path, params=params, headers=_auth("not-a-token"))
    assert response.status_code == 401


@pytest.mark.parametrize("path,params", ROUTES)
def test_route_with_token_answers(api, token, path, params):
    response = api.client.get(path, params=params, headers=_auth(token))
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list) and body
    assert all("uri" in row for row in body)


def test_unit_routes_return_the_unit_rows(api, token):
    expected = [{"uri": UNIT_URI, "symbol": "m", "prefName": "metre", "code": "MTR"}]
    for path, params in ROUTES[:3]:
        response = api.client.get(path, params=params, headers=_auth(token))
        assert response.json() == expected, path


def test_every_metamodel_route_depends_on_the_active_user(api):
    """Also covers /metamodel routes added later."""
    routes = [r for r in api.app.routes if r.path.startswith("/metamodel")]
    assert {r.path for r in routes} == {path for path, _ in ROUTES}
    for route in routes:
        calls = [d.call for d in route.dependant.dependencies]
        assert api.auth_endpoints.get_current_active_user in calls, route.path


def test_login_does_not_change_the_graph_metamodel_queries_read(api, token):
    """The login dependency points the shared connector at the user's
    workspace graph (BE-01); the unit queries must still read the same data
    as before, so the query text must not depend on that graph."""
    connector, sent = api.connector, api.kg_service.queries
    connector.set_graph_uri(str(KG_NS.DefaultGraph))
    connector.search_unit("metre")
    connector.get_unit_by_uri(UNIT_URI)
    connector.get_all_units()
    before = sent[-3:]

    count = len(sent)
    for path, params in ROUTES[:3]:
        response = api.client.get(path, params=params, headers=_auth(token))
        assert response.status_code == 200, path
    after = sent[count:]

    workspace = connector.get_graph_uri()
    assert workspace != str(KG_NS.DefaultGraph)  # the dependency did run
    assert after == before
    assert not any(workspace in query for query in after)
