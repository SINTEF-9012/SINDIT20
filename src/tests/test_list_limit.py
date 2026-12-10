"""The paged list routes bound ``limit`` (B6.7, decision 36).

Without a bound, one request could load the whole workspace graph at any
depth. ``limit`` up to 1000 works as before; a larger one is refused with
FastAPI's 422, not capped. The dataspace list is tested in
test_dataspace_endpoints (its fixture loads the dataspace routes).
"""

import pytest

import tests.test_workspace_isolation as isolation
from sindit.api.paging import MAX_LIMIT

api = isolation.api  # fixture: the API modules with stand-ins
fresh = isolation.fresh

LIST_ROUTES = {
    "/kg/nodes": {},
    "/kg/nodes_by_type": {"type_uri": "urn:samm:sindit.sintef.no:1.0.0#Connection"},
    "/kg/advanced_search_node": {"attribute_value": "x"},
    "/kg/relationship": {},
    "/ai_inference/properties": {},
    "/ai_deployment/deployments": {},
}


def test_max_limit_is_the_decided_bound():
    assert MAX_LIMIT == 1000


@pytest.mark.parametrize("path", sorted(LIST_ROUTES))
def test_limit_at_the_bound_works(fresh, path):
    response = fresh.client.get(
        path,
        params={**LIST_ROUTES[path], "limit": MAX_LIMIT},
        headers=isolation._auth(fresh, "alice"),
    )

    assert response.status_code == 200, response.text
    assert response.json() == []


@pytest.mark.parametrize("path", sorted(LIST_ROUTES))
def test_limit_above_the_bound_is_refused(fresh, path, monkeypatch):
    def no_read(*args, **kwargs):
        raise AssertionError("a refused limit reads nothing")

    monkeypatch.setattr(isolation.SINDITKGConnector, "list_node_uris", no_read)
    monkeypatch.setattr(isolation.SINDITKGConnector, "load_nodes_by_class", no_read)
    response = fresh.client.get(
        path,
        params={**LIST_ROUTES[path], "limit": MAX_LIMIT + 1},
        headers=isolation._auth(fresh, "alice"),
    )

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"] == ["query", "limit"]
    assert error["type"] == "less_than_equal"


def test_every_paged_route_has_the_bound(api):
    """A list route added later gets the bound too: every ``limit`` query
    parameter of the app is the bounded one."""
    bounded = {}
    for route in api.app.routes:
        for param in getattr(getattr(route, "dependant", None), "query_params", []):
            if param.name == "limit":
                bounds = [m.le for m in param.field_info.metadata if hasattr(m, "le")]
                bounded[route.path] = bounds

    assert bounded == {path: [MAX_LIMIT] for path in LIST_ROUTES}
