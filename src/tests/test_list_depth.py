"""The paged list routes and ``GET /kg/node`` bound ``depth`` (B6.11,
decision 37).

``limit`` bounds the items of a page (B6.7), but each item loads the nodes
it links to up to ``depth``. ``depth`` up to 5 works as before; a larger one
is refused with FastAPI's 422, not capped. The defaults stay as they were.
"""

import pytest

import tests.test_workspace_isolation as isolation
from sindit.api.paging import MAX_DEPTH
from sindit.knowledge_graph.graph_model import AbstractAsset

api = isolation.api  # fixture: the API modules with stand-ins
fresh = isolation.fresh

NODE_URI = "http://example.org/asset"

LIST_ROUTES = {
    "/kg/nodes": {},
    "/kg/nodes_by_type": {"type_uri": "urn:samm:sindit.sintef.no:1.0.0#Connection"},
    "/kg/advanced_search_node": {"attribute_value": "x"},
    "/ai_inference/properties": {},
    "/ai_deployment/deployments": {},
}
BOUNDED_ROUTES = {**LIST_ROUTES, "/kg/node": {"node_uri": NODE_URI}}

# ``depth`` query parameters left unbounded: the callback's is ignored
# (deprecated); the AI single-node routes are not in B6.11.
UNBOUNDED = {"/dataspace/node", "/ai_inference/property", "/ai_deployment/deployment"}


def test_max_depth_is_the_decided_bound():
    assert MAX_DEPTH == 5


@pytest.fixture
def loads(monkeypatch):
    """The depth each node load is asked for."""
    depths = []
    connector = isolation.SINDITKGConnector

    def record(original):
        def recording(self, *args, **kwargs):
            depths.append(kwargs.get("depth"))
            return original(self, *args, **kwargs)

        return recording

    for name in ("load_nodes_by_class", "load_all_nodes"):
        monkeypatch.setattr(connector, name, record(getattr(connector, name)))

    def load_node(self, node_uri, depth=1, **kwargs):
        depths.append(depth)
        return AbstractAsset(uri=node_uri, label="asset")

    monkeypatch.setattr(connector, "load_node_by_uri", load_node)
    return depths


@pytest.mark.parametrize("path", sorted(BOUNDED_ROUTES))
def test_depth_at_the_bound_works(fresh, loads, path):
    response = fresh.client.get(
        path,
        params={**BOUNDED_ROUTES[path], "depth": MAX_DEPTH},
        headers=isolation._auth(fresh, "alice"),
    )

    assert response.status_code == 200, response.text
    if path == "/kg/node":
        assert response.json()["uri"] == NODE_URI
        assert loads == [MAX_DEPTH]
    else:
        assert response.json() == []
        # Advanced search loads no node when nothing matches.
        assert set(loads) <= {MAX_DEPTH}


@pytest.mark.parametrize("path", sorted(BOUNDED_ROUTES))
def test_depth_above_the_bound_is_refused(fresh, path, monkeypatch):
    def no_read(*args, **kwargs):
        raise AssertionError("a refused depth reads nothing")

    for name in (
        "list_node_uris",
        "load_nodes_by_class",
        "load_all_nodes",
        "load_node_by_uri",
        "find_node_by_attribute",
    ):
        monkeypatch.setattr(isolation.SINDITKGConnector, name, no_read)
    response = fresh.client.get(
        path,
        params={**BOUNDED_ROUTES[path], "depth": MAX_DEPTH + 1},
        headers=isolation._auth(fresh, "alice"),
    )

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"] == ["query", "depth"]
    assert error["type"] == "less_than_equal"


def test_defaults_are_unchanged(api):
    defaults = {}
    for route in api.app.routes:
        for param in getattr(getattr(route, "dependant", None), "query_params", []):
            if param.name == "depth" and route.path in BOUNDED_ROUTES:
                defaults[route.path] = param.field_info.default

    assert defaults == {
        "/kg/node": 1,
        "/kg/nodes": 1,
        "/kg/nodes_by_type": 1,
        "/kg/advanced_search_node": 1,
        "/ai_inference/properties": 2,
        "/ai_deployment/deployments": 2,
    }


def test_every_depth_but_the_known_ones_has_the_bound(api):
    """A node route added later gets the bound too: every ``depth`` query
    parameter of the app is the bounded one, but for the listed exceptions."""
    bounded = {}
    for route in api.app.routes:
        for param in getattr(getattr(route, "dependant", None), "query_params", []):
            if param.name == "depth" and route.path not in UNBOUNDED:
                bounds = [m.le for m in param.field_info.metadata if hasattr(m, "le")]
                bounded[route.path] = bounds

    assert bounded == {path: [MAX_DEPTH] for path in BOUNDED_ROUTES}
