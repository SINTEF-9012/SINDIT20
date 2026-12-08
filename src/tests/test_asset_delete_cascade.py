"""Deleting an asset or a property collection deletes its own properties
(BE-72, decision 10).

Before, ``DELETE /kg/node`` of an asset removed the asset's triples and the
links to it only: its properties stayed in the graph, out of sight on the
canvas, and an MQTT property kept its runtime, writing every message into the
graph. Now the properties that no other node of the caller's workspace
references (another asset or collection, a relationship) are deleted with it,
each with the cleanup of its own delete: its runtime stops and it is
unpublished from the caller's dataspaces that list it. Members are deleted
before their collection, and the properties before the asset, so a delete
that fails part-way is finished by sending it again.

The routes are tested over HTTP as in test_workspace_isolation.py, whose
fixtures run the SPARQL on an in-memory rdflib dataset and replace the MQTT
client.
"""

import pytest
from rdflib import URIRef

from .test_workspace_isolation import (  # noqa: F401
    CONNECTION,
    EX,
    TOPIC,
    _auth,
    _delete,
    _in_graph,
    _key,
    _mqtt_connection,
    _post,
    api,
    fresh,
)

ASSET = EX + "pump"
OTHER_ASSET = EX + "valve"
COLLECTION = EX + "pump-readings"
OWN = EX + "pump-temperature"
SHARED = EX + "line-pressure"
MEMBER = EX + "pump-speed"
RELATED = EX + "pump-flow"


def _mqtt_property(uri):
    return {
        "uri": uri,
        "label": uri.rsplit("#", 1)[1],
        "streamingTopic": TOPIC,
        "streamingPath": "value",
        "propertyConnection": {"uri": CONNECTION},
    }


def _asset(uri, *properties):
    return {
        "uri": uri,
        "label": uri.rsplit("#", 1)[1],
        "assetProperties": [{"uri": p} for p in properties],
    }


def _collection(uri, *properties):
    return {
        "uri": uri,
        "label": uri.rsplit("#", 1)[1],
        "collectionProperties": [{"uri": p} for p in properties],
    }


def _stored(api, user, uri):
    graph = api.kg_service.dataset.graph(URIRef(api.workspaces[user]))
    return (URIRef(uri), None, None) in graph


def _running(api, user, uri):
    """The runtime of property ``uri`` in ``user``'s workspace, attached to
    its connection; None when it has none."""
    runtime = api.connectors.properties.get(_key(api, user, uri))
    if runtime is None:
        return None
    connector = api.connectors.connections[_key(api, user, CONNECTION)]
    assert connector._observers.get(uri) is runtime
    return runtime


def _mqtt_properties(api, user, *uris):
    _post(api, user, "/kg/connection", _mqtt_connection("broker.invalid"))
    for uri in uris:
        _post(api, user, "/kg/streaming_property", _mqtt_property(uri))
        assert _running(api, user, uri) is not None


def test_an_assets_own_mqtt_property_is_deleted_and_stops(fresh):
    """The asset's only property goes with it, and its runtime is detached
    from the connection, which keeps running."""
    api = fresh
    _mqtt_properties(api, "alice", OWN)
    _post(api, "alice", "/kg/asset", _asset(ASSET, OWN))
    connector = api.connectors.connections[_key(api, "alice", CONNECTION)]

    _delete(api, "alice", ASSET)

    assert not _stored(api, "alice", ASSET)
    assert not _stored(api, "alice", OWN)
    assert _running(api, "alice", OWN) is None
    assert OWN not in connector._observers
    assert _stored(api, "alice", CONNECTION)
    assert api.connectors.connections[_key(api, "alice", CONNECTION)] is connector


def test_a_property_shared_by_two_assets_survives_the_first_delete(fresh):
    """A property the other asset lists stays, running and listed there;
    deleting the other asset too deletes it."""
    api = fresh
    _mqtt_properties(api, "alice", OWN, SHARED)
    _post(api, "alice", "/kg/asset", _asset(ASSET, OWN, SHARED))
    _post(api, "alice", "/kg/asset", _asset(OTHER_ASSET, SHARED))

    _delete(api, "alice", ASSET)

    assert not _stored(api, "alice", OWN)
    assert _stored(api, "alice", SHARED)
    assert _running(api, "alice", SHARED) is not None
    other = _in_graph(api, "alice").load_node_by_uri(OTHER_ASSET)
    assert [str(p.uri) for p in other.assetProperties] == [SHARED]

    _delete(api, "alice", OTHER_ASSET)

    assert not _stored(api, "alice", SHARED)
    assert _running(api, "alice", SHARED) is None


def test_a_property_a_relationship_points_to_survives(fresh):
    """A relationship from another node to the property is a reference too;
    one between the asset and its own property is deleted with them."""
    api = fresh
    _mqtt_properties(api, "alice", OWN, RELATED)
    _post(api, "alice", "/kg/asset", _asset(ASSET, OWN, RELATED))
    _post(api, "alice", "/kg/asset", _asset(OTHER_ASSET))
    for uri, source, target in (
        (EX + "valve-uses-flow", OTHER_ASSET, RELATED),
        (EX + "pump-monitors-temperature", ASSET, OWN),
    ):
        _post(
            api,
            "alice",
            "/kg/relationship",
            {
                "uri": uri,
                "relationshipSource": {"uri": source},
                "relationshipTarget": {"uri": target},
            },
        )

    _delete(api, "alice", ASSET)

    assert not _stored(api, "alice", OWN)
    assert not _stored(api, "alice", EX + "pump-monitors-temperature")
    assert _stored(api, "alice", RELATED)
    assert _running(api, "alice", RELATED) is not None
    assert _stored(api, "alice", EX + "valve-uses-flow")


def test_a_collections_own_properties_go_with_it(fresh):
    """Deleting a collection deletes its unshared members; one another asset
    lists stays."""
    api = fresh
    _mqtt_properties(api, "alice", MEMBER, SHARED)
    _post(api, "alice", "/kg/property_collection", _collection(COLLECTION, MEMBER, SHARED))
    _post(api, "alice", "/kg/asset", _asset(OTHER_ASSET, SHARED))

    _delete(api, "alice", COLLECTION)

    assert not _stored(api, "alice", COLLECTION)
    assert not _stored(api, "alice", MEMBER)
    assert _running(api, "alice", MEMBER) is None
    assert _stored(api, "alice", SHARED)
    assert _running(api, "alice", SHARED) is not None


def test_an_assets_collection_goes_with_its_members(fresh):
    """An asset's own collection is one of its properties: it goes, with its
    own members; a member the asset also lists directly is its own too."""
    api = fresh
    _mqtt_properties(api, "alice", OWN, MEMBER, SHARED)
    _post(api, "alice", "/kg/property_collection", _collection(COLLECTION, MEMBER, OWN))
    _post(api, "alice", "/kg/asset", _asset(ASSET, COLLECTION, OWN, SHARED))
    _post(api, "alice", "/kg/asset", _asset(OTHER_ASSET, SHARED))

    _delete(api, "alice", ASSET)

    for uri in (ASSET, COLLECTION, MEMBER, OWN):
        assert not _stored(api, "alice", uri), uri
    assert _running(api, "alice", MEMBER) is None
    assert _running(api, "alice", OWN) is None
    assert _stored(api, "alice", SHARED)


def test_references_count_in_the_callers_workspace_only(fresh):
    """Bob's asset listing the same property URI in his workspace keeps
    nothing of Alice's; his property and its runtime are left alone."""
    api = fresh
    for user in ("alice", "bob"):
        _mqtt_properties(api, user, OWN)
        _post(api, user, "/kg/asset", _asset(ASSET, OWN))
    _post(api, "bob", "/kg/asset", _asset(OTHER_ASSET, OWN))

    _delete(api, "alice", ASSET)

    assert not _stored(api, "alice", OWN)
    assert _running(api, "alice", OWN) is None
    assert _stored(api, "bob", ASSET)
    assert _stored(api, "bob", OWN)
    assert _running(api, "bob", OWN) is not None


def test_each_deleted_property_is_unpublished_from_the_dataspaces_listing_it(
    fresh, monkeypatch
):
    """The lists are read for the asset and every property it takes before
    anything is deleted; each node is then unpublished from its own."""
    api = fresh
    _mqtt_properties(api, "alice", OWN, SHARED)
    _post(api, "alice", "/kg/asset", _asset(ASSET, OWN, SHARED))
    _post(api, "alice", "/kg/asset", _asset(OTHER_ASSET, SHARED))
    dataspace = EX + "dataspace"
    read, unpublished = [], []

    def listing(node_uri, *, kg_connector):
        assert kg_connector.get_graph_uri() == api.workspaces["alice"]
        assert _stored(api, "alice", node_uri)
        assert _stored(api, "alice", ASSET), "read before any delete"
        read.append(node_uri)
        return [dataspace]

    def unpublish(node_uri, dataspace_uris, *, workspace_uri):
        assert workspace_uri == api.workspaces["alice"]
        unpublished.append((node_uri, dataspace_uris))

    monkeypatch.setattr(api.kg_endpoints, "dataspaces_listing_node", listing)
    monkeypatch.setattr(api.kg_endpoints, "unpublish_node_from_dataspaces", unpublish)

    _delete(api, "alice", ASSET)

    assert sorted(read) == sorted([ASSET, OWN])
    assert sorted(unpublished) == sorted([(ASSET, [dataspace]), (OWN, [dataspace])])


def test_a_failed_dataspace_read_deletes_nothing(fresh, monkeypatch):
    api = fresh
    _mqtt_properties(api, "alice", OWN)
    _post(api, "alice", "/kg/asset", _asset(ASSET, OWN))

    def listing(node_uri, *, kg_connector):
        if node_uri == OWN:
            raise RuntimeError("dataspace node unreadable")
        return []

    monkeypatch.setattr(api.kg_endpoints, "dataspaces_listing_node", listing)

    response = api.client.delete(
        "/kg/node", params={"node_uri": ASSET}, headers=_auth(api, "alice")
    )

    assert response.status_code == 500
    assert _stored(api, "alice", ASSET)
    assert _stored(api, "alice", OWN)
    assert _running(api, "alice", OWN) is not None


@pytest.mark.parametrize("failing", [MEMBER, COLLECTION, ASSET])
def test_a_delete_that_fails_part_way_is_finished_by_a_retry(
    fresh, monkeypatch, failing
):
    """Whichever node's delete fails, the asset is still stored with what is
    left of its own properties, and sending the delete again removes them."""
    api = fresh
    _mqtt_properties(api, "alice", OWN, MEMBER)
    _post(api, "alice", "/kg/property_collection", _collection(COLLECTION, MEMBER))
    _post(api, "alice", "/kg/asset", _asset(ASSET, COLLECTION, OWN))
    connector_class = type(_in_graph(api, "alice"))
    delete_node = connector_class.delete_node

    def failing_delete(self, node_uri):
        if str(node_uri) == failing:
            raise RuntimeError("graph unavailable")
        return delete_node(self, node_uri)

    monkeypatch.setattr(connector_class, "delete_node", failing_delete)
    response = api.client.delete(
        "/kg/node", params={"node_uri": ASSET}, headers=_auth(api, "alice")
    )
    assert response.status_code == 500
    assert _stored(api, "alice", ASSET)
    assert _stored(api, "alice", failing)

    monkeypatch.setattr(connector_class, "delete_node", delete_node)
    _delete(api, "alice", ASSET)

    for uri in (ASSET, COLLECTION, MEMBER, OWN):
        assert not _stored(api, "alice", uri), uri
    assert _running(api, "alice", OWN) is None
    assert _running(api, "alice", MEMBER) is None
