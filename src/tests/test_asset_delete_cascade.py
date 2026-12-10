"""Deleting an asset or a property collection deletes its own properties
(BE-72, decision 10).

Before, ``DELETE /kg/node`` of an asset removed the asset's triples and the
links to it only: its properties stayed in the graph, out of sight on the
canvas, and an MQTT property kept its runtime, writing every message into the
graph. Now the properties that no other node of the caller's workspace
references (another asset or collection, a relationship) are deleted with it,
each with the cleanup of its own delete: its runtime stops and it is
unpublished from the caller's dataspaces that list it. Properties listed
through inline (blank-node) collections count too, and the inline
collections nothing else refers to go with the asset. Runtimes and offers
are cleaned up first, then one update deletes everything, so a delete that
fails is finished by sending it again.

The routes are tested over HTTP as in test_workspace_isolation.py, whose
fixtures run the SPARQL on an in-memory rdflib dataset and replace the MQTT
client.
"""

import types

import pytest
from rdflib import RDF, RDFS, BNode, Literal, URIRef

from sindit.knowledge_graph.ai_inference_model import AIInferenceProperty
from sindit.knowledge_graph.graph_model import GRAPH_MODEL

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
PREDICTION = EX + "pump-wear"
OTHER_PREDICTION = EX + "valve-wear"
PENDING = GRAPH_MODEL.pendingInlineDelete


@pytest.fixture
def cascade(fresh):  # noqa: F811 - the route harness, imported above
    """An empty graph and no runtimes (``fresh`` of test_workspace_isolation)."""
    return fresh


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


def _stored(env, user, uri):
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces[user]))
    return (URIRef(uri), None, None) in graph


def _running(env, user, uri):
    """The runtime of property ``uri`` in ``user``'s workspace, attached to
    its connection; None when it has none."""
    runtime = env.connectors.properties.get(_key(env, user, uri))
    if runtime is None:
        return None
    connector = env.connectors.connections[_key(env, user, CONNECTION)]
    assert connector._observers.get(uri) is runtime
    return runtime


def _mqtt_properties(env, user, *uris):
    _post(env, user, "/kg/connection", _mqtt_connection("broker.invalid"))
    for uri in uris:
        _post(env, user, "/kg/streaming_property", _mqtt_property(uri))
        assert _running(env, user, uri) is not None


def test_an_assets_own_mqtt_property_is_deleted_and_stops(cascade):
    """The asset's only property goes with it, and its runtime is detached
    from the connection, which keeps running."""
    env = cascade
    _mqtt_properties(env, "alice", OWN)
    _post(env, "alice", "/kg/asset", _asset(ASSET, OWN))
    connector = env.connectors.connections[_key(env, "alice", CONNECTION)]

    _delete(env, "alice", ASSET)

    assert not _stored(env, "alice", ASSET)
    assert not _stored(env, "alice", OWN)
    assert _running(env, "alice", OWN) is None
    assert OWN not in connector._observers
    assert _stored(env, "alice", CONNECTION)
    assert env.connectors.connections[_key(env, "alice", CONNECTION)] is connector


def test_a_property_shared_by_two_assets_survives_the_first_delete(cascade):
    """A property the other asset lists stays, running and listed there;
    deleting the other asset too deletes it."""
    env = cascade
    _mqtt_properties(env, "alice", OWN, SHARED)
    _post(env, "alice", "/kg/asset", _asset(ASSET, OWN, SHARED))
    _post(env, "alice", "/kg/asset", _asset(OTHER_ASSET, SHARED))

    _delete(env, "alice", ASSET)

    assert not _stored(env, "alice", OWN)
    assert _stored(env, "alice", SHARED)
    assert _running(env, "alice", SHARED) is not None
    other = _in_graph(env, "alice").load_node_by_uri(OTHER_ASSET)
    assert [str(p.uri) for p in other.assetProperties] == [SHARED]

    _delete(env, "alice", OTHER_ASSET)

    assert not _stored(env, "alice", SHARED)
    assert _running(env, "alice", SHARED) is None


def test_a_property_a_relationship_points_to_survives(cascade):
    """A relationship from another node to the property is a reference too;
    one between the asset and its own property is deleted with them."""
    env = cascade
    _mqtt_properties(env, "alice", OWN, RELATED)
    _post(env, "alice", "/kg/asset", _asset(ASSET, OWN, RELATED))
    _post(env, "alice", "/kg/asset", _asset(OTHER_ASSET))
    for uri, source, target in (
        (EX + "valve-uses-flow", OTHER_ASSET, RELATED),
        (EX + "pump-monitors-temperature", ASSET, OWN),
    ):
        _post(
            env,
            "alice",
            "/kg/relationship",
            {
                "uri": uri,
                "relationshipSource": {"uri": source},
                "relationshipTarget": {"uri": target},
            },
        )

    _delete(env, "alice", ASSET)

    assert not _stored(env, "alice", OWN)
    assert not _stored(env, "alice", EX + "pump-monitors-temperature")
    assert _stored(env, "alice", RELATED)
    assert _running(env, "alice", RELATED) is not None
    assert _stored(env, "alice", EX + "valve-uses-flow")


def test_a_collections_own_properties_go_with_it(cascade):
    """Deleting a collection deletes its unshared members; one another asset
    lists stays."""
    env = cascade
    _mqtt_properties(env, "alice", MEMBER, SHARED)
    _post(
        env, "alice", "/kg/property_collection", _collection(COLLECTION, MEMBER, SHARED)
    )
    _post(env, "alice", "/kg/asset", _asset(OTHER_ASSET, SHARED))

    _delete(env, "alice", COLLECTION)

    assert not _stored(env, "alice", COLLECTION)
    assert not _stored(env, "alice", MEMBER)
    assert _running(env, "alice", MEMBER) is None
    assert _stored(env, "alice", SHARED)
    assert _running(env, "alice", SHARED) is not None


def test_an_assets_collection_goes_with_its_members(cascade):
    """An asset's own collection is one of its properties: it goes, with its
    own members; a member the asset also lists directly is its own too."""
    env = cascade
    _mqtt_properties(env, "alice", OWN, MEMBER, SHARED)
    _post(env, "alice", "/kg/property_collection", _collection(COLLECTION, MEMBER, OWN))
    _post(env, "alice", "/kg/asset", _asset(ASSET, COLLECTION, OWN, SHARED))
    _post(env, "alice", "/kg/asset", _asset(OTHER_ASSET, SHARED))

    _delete(env, "alice", ASSET)

    for uri in (ASSET, COLLECTION, MEMBER, OWN):
        assert not _stored(env, "alice", uri), uri
    assert _running(env, "alice", MEMBER) is None
    assert _running(env, "alice", OWN) is None
    assert _stored(env, "alice", SHARED)


def test_references_count_in_the_callers_workspace_only(cascade):
    """Bob's asset listing the same property URI in his workspace keeps
    nothing of Alice's; his property and its runtime are left alone."""
    env = cascade
    for user in ("alice", "bob"):
        _mqtt_properties(env, user, OWN)
        _post(env, user, "/kg/asset", _asset(ASSET, OWN))
    _post(env, "bob", "/kg/asset", _asset(OTHER_ASSET, OWN))

    _delete(env, "alice", ASSET)

    assert not _stored(env, "alice", OWN)
    assert _running(env, "alice", OWN) is None
    assert _stored(env, "bob", ASSET)
    assert _stored(env, "bob", OWN)
    assert _running(env, "bob", OWN) is not None


def test_each_deleted_property_is_unpublished_from_the_dataspaces_listing_it(
    cascade, monkeypatch
):
    """The lists are read for the asset and every property it takes before
    anything is deleted; each node is then unpublished from its own."""
    env = cascade
    _mqtt_properties(env, "alice", OWN, SHARED)
    _post(env, "alice", "/kg/asset", _asset(ASSET, OWN, SHARED))
    _post(env, "alice", "/kg/asset", _asset(OTHER_ASSET, SHARED))
    dataspace = EX + "dataspace"
    read, unpublished = [], []

    def listing(node_uris, *, kg_connector):
        assert kg_connector.get_graph_uri() == env.workspaces["alice"]
        assert all(_stored(env, "alice", uri) for uri in node_uris)
        read.append(sorted(node_uris))
        return {uri: [dataspace] for uri in node_uris}

    def unpublish(node_uri, dataspace_uris, *, workspace_uri):
        assert workspace_uri == env.workspaces["alice"]
        unpublished.append((node_uri, dataspace_uris))

    monkeypatch.setattr(env.kg_endpoints, "dataspaces_listing_nodes", listing)
    monkeypatch.setattr(env.kg_endpoints, "unpublish_node_from_dataspaces", unpublish)

    _delete(env, "alice", ASSET)

    assert read == [sorted([ASSET, OWN])]  # once, before any delete
    assert sorted(unpublished) == sorted([(ASSET, [dataspace]), (OWN, [dataspace])])


def test_a_failed_dataspace_read_deletes_nothing(cascade, monkeypatch):
    env = cascade
    _mqtt_properties(env, "alice", OWN)
    _post(env, "alice", "/kg/asset", _asset(ASSET, OWN))

    def listing(node_uris, *, kg_connector):
        raise RuntimeError("dataspace node unreadable")

    monkeypatch.setattr(env.kg_endpoints, "dataspaces_listing_nodes", listing)

    response = env.client.delete(
        "/kg/node", params={"node_uri": ASSET}, headers=_auth(env, "alice")
    )

    assert response.status_code == 500
    assert _stored(env, "alice", ASSET)
    assert _stored(env, "alice", OWN)
    assert _running(env, "alice", OWN) is not None


@pytest.mark.parametrize("applied", [False, True], ids=["refused", "applied"])
def test_a_delete_that_fails_is_finished_by_a_retry(cascade, monkeypatch, applied):
    """The asset, its properties and its inline collections are deleted in
    one update. When it fails, also after the graph applied it (an answer
    lost), every runtime is stopped and every offer withdrawn, a runtime a
    refresh started meanwhile too, and the graph holds all of them or none:
    sending the delete again removes the rest."""
    env = cascade
    _mqtt_properties(env, "alice", OWN, MEMBER, RELATED)
    _post(env, "alice", "/kg/property_collection", _collection(COLLECTION, MEMBER))
    _post(env, "alice", "/kg/asset", _asset(ASSET, COLLECTION, OWN))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    inline = _inline_collection(
        graph, COLLECTION, RELATED, predicate=GRAPH_MODEL.collectionProperties
    )
    connector_class = type(_in_graph(env, "alice"))
    delete_with_owned = connector_class.delete_with_owned
    unpublished = []
    monkeypatch.setattr(
        env.kg_endpoints,
        "dataspaces_listing_nodes",
        lambda uris, *, kg_connector: {uri: [EX + "dataspace"] for uri in uris},
    )
    monkeypatch.setattr(
        env.kg_endpoints,
        "unpublish_node_from_dataspaces",
        lambda uri, dataspaces, *, workspace_uri: unpublished.append(uri),
    )

    def failing_delete(self, node, owned):
        # A refresh starts a property again before the graph delete.
        env.connectors.update_property_node(
            self.load_node_by_uri(MEMBER), username="alice", kg_connector=self
        )
        assert _running(env, "alice", MEMBER) is not None
        if applied:
            delete_with_owned(self, node, owned)
        raise RuntimeError("graph unavailable")

    monkeypatch.setattr(connector_class, "delete_with_owned", failing_delete)
    response = env.client.delete(
        "/kg/node", params={"node_uri": ASSET}, headers=_auth(env, "alice")
    )
    assert response.status_code == 500
    assert sorted(unpublished) == sorted([ASSET, COLLECTION, MEMBER, OWN, RELATED])
    for uri in (MEMBER, OWN, RELATED):
        assert _running(env, "alice", uri) is None, uri
    for uri in (ASSET, COLLECTION, MEMBER, OWN, RELATED):
        assert _stored(env, "alice", uri) is not applied, uri
    assert ((inline, None, None) in graph) is not applied

    monkeypatch.setattr(connector_class, "delete_with_owned", delete_with_owned)
    if not applied:
        _delete(env, "alice", ASSET)

    for uri in (ASSET, COLLECTION, MEMBER, OWN, RELATED):
        assert not _stored(env, "alice", uri), uri
    assert (inline, None, None) not in graph
    assert not list(graph.triples((None, PENDING, None)))


def test_a_property_an_ai_inference_property_reads_survives(cascade):
    """An AI inference property naming the property in its ``inputMapping``
    (a JSON text, no link) refers to it; one the asset owns does not keep
    it."""
    env = cascade
    _mqtt_properties(env, "alice", OWN, SHARED)
    _post(env, "alice", "/kg/asset", _asset(ASSET, OWN, SHARED, PREDICTION))
    kg = _in_graph(env, "alice")
    for uri, reads in ((PREDICTION, OWN), (OTHER_PREDICTION, SHARED)):
        kg.save_node(
            AIInferenceProperty(uri=uri, label="prediction", inputMapping={"x": reads})
        )

    _delete(env, "alice", ASSET)

    assert not _stored(env, "alice", PREDICTION)
    assert not _stored(env, "alice", OWN)
    assert _stored(env, "alice", SHARED)
    assert _running(env, "alice", SHARED) is not None


def test_only_named_members_that_are_known_properties_go(cascade):
    """A blank-node member that is no collection and a member of no known
    class stay as they are, and a literal naming a property is no link to
    it: the asset is deleted and the property the literal names stays."""
    env = cascade
    _mqtt_properties(env, "alice", OWN, SHARED)
    _post(env, "alice", "/kg/asset", _asset(ASSET, OWN))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    blank, unknown = BNode(), URIRef(EX + "unknown-kind")
    graph.add((URIRef(ASSET), GRAPH_MODEL.assetProperties, blank))
    graph.add((blank, RDFS.label, Literal("inline")))
    graph.add((URIRef(ASSET), GRAPH_MODEL.assetProperties, unknown))
    graph.add((unknown, RDF.type, URIRef(EX + "SomethingElse")))
    graph.add((URIRef(ASSET), GRAPH_MODEL.assetProperties, Literal(SHARED)))

    _delete(env, "alice", ASSET)

    assert not _stored(env, "alice", ASSET)
    assert not _stored(env, "alice", OWN)
    assert (blank, None, None) in graph
    assert (unknown, None, None) in graph
    assert _stored(env, "alice", SHARED)
    assert _running(env, "alice", SHARED) is not None


def _inline_collection(graph, owner, *members, predicate=GRAPH_MODEL.assetProperties):
    """An inline (blank-node) collection listed under ``owner``."""
    collection = BNode()
    owner = owner if isinstance(owner, BNode) else URIRef(owner)
    graph.add((owner, predicate, collection))
    graph.add((collection, RDF.type, GRAPH_MODEL.PropertyCollection))
    for member in members:
        graph.add((collection, GRAPH_MODEL.collectionProperties, URIRef(member)))
    return collection


def _triples_of(graph, node):
    return set(graph.triples((node, None, None))) | set(
        graph.triples((None, None, node))
    )


def test_an_inline_collection_goes_with_its_unshared_properties(cascade):
    """The asset's inline (blank-node) collection goes with it, and so do the
    properties it lists that nothing else refers to (runtimes stopped). A
    property another asset's inline collection lists stays, and that
    collection is unchanged; deleting that asset too deletes it."""
    env = cascade
    _mqtt_properties(env, "alice", OWN, MEMBER, SHARED)
    _post(env, "alice", "/kg/asset", _asset(ASSET, OWN))
    _post(env, "alice", "/kg/asset", _asset(OTHER_ASSET))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    inline = _inline_collection(graph, ASSET, MEMBER, SHARED, OWN)
    graph.add((inline, RDFS.label, Literal("readings")))
    others = _inline_collection(graph, OTHER_ASSET, SHARED)
    before = _triples_of(graph, others)

    _delete(env, "alice", ASSET)

    assert _triples_of(graph, inline) == set()
    for uri in (ASSET, OWN, MEMBER):
        assert not _stored(env, "alice", uri), uri
        assert _running(env, "alice", uri) is None, uri
    assert _stored(env, "alice", SHARED)
    assert _running(env, "alice", SHARED) is not None
    assert _triples_of(graph, others) == before

    _delete(env, "alice", OTHER_ASSET)

    assert _triples_of(graph, others) == set()
    assert not _stored(env, "alice", SHARED)
    assert _running(env, "alice", SHARED) is None
    assert not list(graph.triples((None, PENDING, None)))


def test_a_collections_inline_collections_go_with_it(cascade):
    """Deleting a named collection takes its inline collections and their
    unshared properties too."""
    env = cascade
    _mqtt_properties(env, "alice", MEMBER)
    _post(env, "alice", "/kg/property_collection", _collection(COLLECTION))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    inline = _inline_collection(
        graph, COLLECTION, MEMBER, predicate=GRAPH_MODEL.collectionProperties
    )

    _delete(env, "alice", COLLECTION)

    assert _triples_of(graph, inline) == set()
    assert not _stored(env, "alice", MEMBER)
    assert _running(env, "alice", MEMBER) is None


@pytest.mark.parametrize("kept", [False, True], ids=["owned", "referred"])
def test_nested_inline_collections(cascade, kept):
    """asset -> inline -> inline -> property: all go with the asset. When
    another asset refers to the inner collection (any predicate), it stays
    with its property; the outer one goes."""
    env = cascade
    _mqtt_properties(env, "alice", MEMBER)
    _post(env, "alice", "/kg/asset", _asset(ASSET))
    _post(env, "alice", "/kg/asset", _asset(OTHER_ASSET))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    outer = _inline_collection(graph, ASSET)
    inner = _inline_collection(
        graph, outer, MEMBER, predicate=GRAPH_MODEL.collectionProperties
    )
    if kept:
        graph.add((URIRef(OTHER_ASSET), RDFS.seeAlso, inner))
    before = set(graph.triples((inner, None, None)))

    _delete(env, "alice", ASSET)

    assert _triples_of(graph, outer) == set()
    assert _stored(env, "alice", MEMBER) is kept
    assert (_running(env, "alice", MEMBER) is not None) is kept
    if kept:
        assert set(graph.triples((inner, None, None))) == before
    else:
        assert _triples_of(graph, inner) == set()
    assert not list(graph.triples((None, PENDING, None)))


def test_what_a_staying_inline_collection_lists_stays(cascade):
    """asset -> inline -> inline -> inline -> property, another asset refers
    to the outermost: all three stay, with their property, unchanged."""
    env = cascade
    _mqtt_properties(env, "alice", MEMBER)
    _post(env, "alice", "/kg/asset", _asset(ASSET))
    _post(env, "alice", "/kg/asset", _asset(OTHER_ASSET))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    outer = _inline_collection(graph, ASSET)
    middle = _inline_collection(
        graph, outer, predicate=GRAPH_MODEL.collectionProperties
    )
    inner = _inline_collection(
        graph, middle, MEMBER, predicate=GRAPH_MODEL.collectionProperties
    )
    graph.add((URIRef(OTHER_ASSET), RDFS.seeAlso, outer))
    before = {
        node: set(graph.triples((node, None, None))) for node in (outer, middle, inner)
    }

    _delete(env, "alice", ASSET)

    for node, triples in before.items():
        assert set(graph.triples((node, None, None))) == triples
    assert _stored(env, "alice", MEMBER)
    assert _running(env, "alice", MEMBER) is not None
    assert not list(graph.triples((None, PENDING, None)))


def test_an_inline_collection_reached_two_ways_goes_once_all_go(cascade):
    """The asset lists a named collection and an inline one; the named
    collection lists a second inline collection, which the first refers to
    (``rdfs:seeAlso``). Both inline collections go, and the property the
    second lists (round 6 on !50: it was left listed by an orphan)."""
    env = cascade
    _mqtt_properties(env, "alice", MEMBER)
    _post(env, "alice", "/kg/property_collection", _collection(COLLECTION))
    _post(env, "alice", "/kg/asset", _asset(ASSET, COLLECTION))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    first = _inline_collection(graph, ASSET)
    second = _inline_collection(
        graph, COLLECTION, MEMBER, predicate=GRAPH_MODEL.collectionProperties
    )
    graph.add((first, RDFS.seeAlso, second))

    _delete(env, "alice", ASSET)

    for inline in (first, second):
        assert _triples_of(graph, inline) == set()
    for uri in (ASSET, COLLECTION, MEMBER):
        assert not _stored(env, "alice", uri), uri
    assert _running(env, "alice", MEMBER) is None


def test_inline_collections_referring_to_each_other_go_together(cascade):
    """Two inline collections of the asset that refer to each other go;
    nothing that stays refers to them."""
    env = cascade
    _mqtt_properties(env, "alice", MEMBER)
    _post(env, "alice", "/kg/asset", _asset(ASSET))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    first = _inline_collection(graph, ASSET)
    second = _inline_collection(
        graph, first, MEMBER, predicate=GRAPH_MODEL.collectionProperties
    )
    graph.add((second, RDFS.seeAlso, first))

    _delete(env, "alice", ASSET)

    for inline in (first, second):
        assert _triples_of(graph, inline) == set()
    assert not _stored(env, "alice", MEMBER)


@pytest.mark.parametrize("kept", [False, True], ids=["owned", "referred"])
def test_a_cycle_through_a_named_collection(cascade, kept):
    """asset -> inline collection -> named collection -> the inline one and
    a property: nothing else refers to the cycle, so all of it goes (round 1
    on !55); with another asset referring to the named collection, all of
    it stays."""
    env = cascade
    _mqtt_properties(env, "alice", MEMBER)
    _post(env, "alice", "/kg/property_collection", _collection(COLLECTION, MEMBER))
    _post(env, "alice", "/kg/asset", _asset(ASSET))
    _post(env, "alice", "/kg/asset", _asset(OTHER_ASSET, *([COLLECTION] * kept)))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    inline = _inline_collection(graph, ASSET, COLLECTION)
    graph.add((URIRef(COLLECTION), GRAPH_MODEL.collectionProperties, inline))

    _delete(env, "alice", ASSET)

    assert ((inline, None, None) in graph) is kept
    for uri in (COLLECTION, MEMBER):
        assert _stored(env, "alice", uri) is kept, uri
    assert (_running(env, "alice", MEMBER) is not None) is kept
    assert not list(graph.triples((None, PENDING, None)))


def test_a_literal_naming_the_asset_is_no_relationship_end(cascade):
    """A relationship whose source is a literal with the asset's URI is not
    deleted with the asset, so it keeps its target, an inline collection of
    the asset, and the property listed there (round 1 on !55)."""
    env = cascade
    _mqtt_properties(env, "alice", MEMBER)
    _post(env, "alice", "/kg/asset", _asset(ASSET))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    inline = _inline_collection(graph, ASSET, MEMBER)
    relationship = URIRef(EX + "imported-uses")
    graph.add((relationship, RDF.type, GRAPH_MODEL.UsesRelationship))
    graph.add((relationship, GRAPH_MODEL.relationshipSource, Literal(ASSET)))
    graph.add((relationship, GRAPH_MODEL.relationshipTarget, inline))

    _delete(env, "alice", ASSET)

    assert (relationship, GRAPH_MODEL.relationshipTarget, inline) in graph
    assert (inline, GRAPH_MODEL.collectionProperties, URIRef(MEMBER)) in graph
    assert _stored(env, "alice", MEMBER)
    assert _running(env, "alice", MEMBER) is not None


def test_an_inline_ai_inference_property_keeps_what_it_reads(cascade):
    """Another asset's inline AI inference property naming a property in
    its ``inputMapping`` keeps it (round 1 on !55)."""
    env = cascade
    _mqtt_properties(env, "alice", MEMBER, SHARED)
    _post(env, "alice", "/kg/asset", _asset(ASSET))
    _post(env, "alice", "/kg/asset", _asset(OTHER_ASSET))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    own = _inline_collection(graph, ASSET, MEMBER, SHARED)
    prediction = BNode()
    graph.add((URIRef(OTHER_ASSET), GRAPH_MODEL.assetProperties, prediction))
    graph.add((prediction, RDF.type, GRAPH_MODEL.AIInferenceProperty))
    graph.add((prediction, GRAPH_MODEL.inputMapping, Literal('{"x": "%s"}' % SHARED)))

    _delete(env, "alice", ASSET)

    assert _triples_of(graph, own) == set()
    assert not _stored(env, "alice", MEMBER)
    assert _stored(env, "alice", SHARED)
    assert _running(env, "alice", SHARED) is not None


@pytest.mark.parametrize("named", [True, False], ids=["named", "blank"])
def test_an_input_mapping_link_to_an_inline_collection_keeps_it(cascade, named):
    """An ``inputMapping`` triple whose object is a node, not a JSON text
    (imported), is a link like any other: the inline collection it points
    to stays with its property (round 2 on !55)."""
    env = cascade
    _mqtt_properties(env, "alice", MEMBER)
    _post(env, "alice", "/kg/asset", _asset(ASSET))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    shared = _inline_collection(graph, ASSET, MEMBER)
    referrer = URIRef(EX + "imported") if named else BNode()
    graph.add((referrer, RDFS.label, Literal("imported")))
    graph.add((referrer, GRAPH_MODEL.inputMapping, shared))
    before = set(graph.triples((shared, None, None)))

    _delete(env, "alice", ASSET)

    assert set(graph.triples((shared, None, None))) == before
    assert _stored(env, "alice", MEMBER)
    assert _running(env, "alice", MEMBER) is not None


def test_unrelated_and_marked_nodes_are_left_alone(cascade):
    """An orphaned inline collection, and nodes (named or blank) that carry
    the mark predicate already, keep all their triples (round 5 and 6 on
    !50: a fixed mark deleted them)."""
    env = cascade
    _mqtt_properties(env, "alice", OWN, MEMBER)
    _post(env, "alice", "/kg/asset", _asset(ASSET, OWN))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    _inline_collection(graph, ASSET)
    orphan = BNode()
    graph.add((orphan, RDF.type, GRAPH_MODEL.PropertyCollection))
    graph.add((orphan, GRAPH_MODEL.collectionProperties, URIRef(MEMBER)))
    named = URIRef(EX + "imported")
    marked = BNode()
    for node in (named, marked):
        graph.add((node, PENDING, Literal(True)))
        graph.add((node, RDFS.label, Literal("imported")))
    before = {node: _triples_of(graph, node) for node in (orphan, named, marked)}

    _delete(env, "alice", ASSET)

    assert not _stored(env, "alice", OWN)
    for node, triples in before.items():
        assert _triples_of(graph, node) == triples
    assert _stored(env, "alice", MEMBER)
    assert _running(env, "alice", MEMBER) is not None


def test_a_relationship_to_an_inline_collection(cascade):
    """A relationship between the asset and its inline collection goes with
    them; one from another asset keeps the collection and its property."""
    env = cascade
    _mqtt_properties(env, "alice", MEMBER, SHARED)
    _post(env, "alice", "/kg/asset", _asset(ASSET))
    _post(env, "alice", "/kg/asset", _asset(OTHER_ASSET))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    own = _inline_collection(graph, ASSET, MEMBER)
    kept = _inline_collection(graph, ASSET, SHARED)
    for uri, source, target in (
        (EX + "pump-uses", ASSET, own),
        (EX + "valve-uses", OTHER_ASSET, kept),
    ):
        relationship = URIRef(uri)
        graph.add((relationship, RDF.type, GRAPH_MODEL.UsesRelationship))
        graph.add((relationship, GRAPH_MODEL.relationshipSource, URIRef(source)))
        graph.add((relationship, GRAPH_MODEL.relationshipTarget, target))

    _delete(env, "alice", ASSET)

    assert _triples_of(graph, own) == set()
    assert not _stored(env, "alice", MEMBER)
    assert not _stored(env, "alice", EX + "pump-uses")
    assert (kept, GRAPH_MODEL.collectionProperties, URIRef(SHARED)) in graph
    assert _stored(env, "alice", SHARED)
    assert _running(env, "alice", SHARED) is not None


def test_only_an_assets_and_a_collections_own_lists_are_followed(cascade):
    """A ``collectionProperties`` link on a property that is no collection
    (imported data) makes nothing its own."""
    env = cascade
    _mqtt_properties(env, "alice", OWN, MEMBER)
    _post(env, "alice", "/kg/asset", _asset(ASSET, OWN))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    graph.add((URIRef(OWN), GRAPH_MODEL.collectionProperties, URIRef(MEMBER)))

    _delete(env, "alice", ASSET)

    assert not _stored(env, "alice", OWN)
    assert _stored(env, "alice", MEMBER)
    assert _running(env, "alice", MEMBER) is not None


def test_a_delete_with_nothing_to_unpublish_reads_no_dataspace():
    """Deleting a connection or a deployment lists no node: no running
    dataspace is read, so one that cannot be read does not stop the
    delete."""
    from sindit.dataspace import setup_dataspace

    class Unreadable:
        def get_graph_uri(self):
            return "http://example.org/workspace"

        def get_dataspace_node_by_uri(self, uri):
            raise RuntimeError("dataspace node unreadable")

    key = setup_dataspace._connector_key(
        "http://example.org/workspace", EX + "dataspace"
    )
    running = types.SimpleNamespace(uri=EX + "dataspace")
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(setup_dataspace.dataspace_connectors, key, running)
        assert (
            setup_dataspace.dataspaces_listing_nodes([], kg_connector=Unreadable())
            == {}
        )
        with pytest.raises(RuntimeError):
            setup_dataspace.dataspaces_listing_nodes([OWN], kg_connector=Unreadable())


def test_an_inline_collection_under_a_plain_property_is_not_followed(cascade):
    """A ``collectionProperties`` link from a property that is no collection
    to an inline collection (imported data) makes nothing its own."""
    env = cascade
    _mqtt_properties(env, "alice", OWN, MEMBER)
    _post(env, "alice", "/kg/asset", _asset(ASSET, OWN))
    graph = env.kg_service.dataset.graph(URIRef(env.workspaces["alice"]))
    _inline_collection(graph, OWN, MEMBER, predicate=GRAPH_MODEL.collectionProperties)

    _delete(env, "alice", ASSET)

    assert not _stored(env, "alice", OWN)
    assert _stored(env, "alice", MEMBER)
    assert _running(env, "alice", MEMBER) is not None
