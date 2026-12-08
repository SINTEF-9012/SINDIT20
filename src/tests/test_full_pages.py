"""List endpoints return full pages (BE-60).

The list queries cut a page (OFFSET/LIMIT) of the nodes whose class is a
loadable class or extends one, and the nodes that could not be loaded (a class
not in the class mapping, such as a subclass defined only in the ontology)
were dropped afterwards. A page could then be short while more nodes followed,
and a client that stops at the first short page did not see them. The queries
now only list nodes of the loadable classes, and a node with several classes
is loaded with one that is loadable.

The queries run against an in-memory rdflib dataset in place of GraphDB.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from rdflib import RDF, RDFS, Dataset, Graph, Literal, Namespace, URIRef

import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.common.semantic_knowledge_graph.rdf_model import RDFModel
from sindit.knowledge_graph.graph_model import (
    GRAPH_MODEL,
    AbstractAsset,
    NodeURIClassMapping,
    StreamingProperty,
)
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.knowledge_graph.relationship_model import RelationshipURIClassMapping

SAMM = Namespace("urn:samm:org.eclipse.esmf.samm:meta-model:2.1.0#")
NS = "http://sindit.sintef.no/2.0#"
GRAPH = NS + "workspace-a"
# a class of the ontology that extends a loadable class but is not mapped
UNMAPPED = URIRef("urn:samm:sindit.sintef.no:1.0.0#SpecialAsset")
LIMIT = 2


class InMemoryKG:
    """SemanticKGPersistenceService stand-in that runs queries with rdflib."""

    def __init__(self):
        self.ds = Dataset()

    def graph_query(self, query, accept_content):
        result = self.ds.query(query)
        if accept_content == "text/csv":
            return result.serialize(format="csv").decode()
        return result.graph.serialize(format="turtle")


@pytest.fixture
def kg(monkeypatch):
    # query templates are opened relative to the package directory
    monkeypatch.chdir(Path(kg_connector_module.__file__).parents[1])
    service = InMemoryKG()
    # the class hierarchy is read outside the workspace graph
    service.ds.add((UNMAPPED, SAMM.extends, GRAPH_MODEL.AbstractAsset))
    graph = service.ds.graph(URIRef(GRAPH))
    loadable = []
    for i in range(10):
        node = URIRef(f"{NS}node{i:02d}")
        if i % 3 == 1:
            # not loadable: only an unmapped class
            graph.add((node, RDF.type, UNMAPPED))
        else:
            if i % 3 == 2:
                # an unmapped class first, then a loadable one
                graph.add((node, RDF.type, UNMAPPED))
            graph.add((node, RDF.type, GRAPH_MODEL.AbstractAsset))
            loadable.append(str(node))
        graph.add((node, RDFS.label, Literal(f"item {i}")))
    # a labelled subject without any class is not a node either
    graph.add((URIRef(NS + "node99"), RDFS.label, Literal("item 99")))
    connector = SINDITKGConnector(service).for_graph(GRAPH)
    return SimpleNamespace(service=service, connector=connector, loadable=loadable)


def read_all_pages(load_page):
    """Read pages as a client does: until the first short page."""
    pages = []
    skip = 0
    while True:
        page = [str(node.uri) for node in load_page(skip, LIMIT)]
        pages.append(page)
        if len(page) < LIMIT:
            return pages
        skip += LIMIT


@pytest.mark.parametrize(
    "load_page",
    [
        lambda c, skip, limit: c.load_all_nodes(skip=skip, limit=limit),
        lambda c, skip, limit: c.load_nodes_by_class(
            str(GRAPH_MODEL.AbstractAsset), skip=skip, limit=limit
        ),
        lambda c, skip, limit: c.find_node_by_attribute(
            None, "label", "item", operator="starts_with", skip=skip, limit=limit
        ),
        lambda c, skip, limit: c.find_node_by_attribute(
            str(GRAPH_MODEL.AbstractAsset),
            "label",
            "item",
            operator="starts_with",
            skip=skip,
            limit=limit,
        ),
    ],
    ids=["all_nodes", "nodes_by_type", "search", "search_by_type"],
)
def test_every_page_but_the_last_is_full(kg, load_page):
    pages = read_all_pages(lambda skip, limit: load_page(kg.connector, skip, limit))

    assert all(len(page) == LIMIT for page in pages[:-1])
    assert [uri for page in pages for uri in page] == kg.loadable


def test_node_uri_list_has_only_loadable_nodes(kg):
    assert kg.connector.list_node_uris(limit=100) == kg.loadable
    assert kg.connector.list_node_uris(after=NS + "node04", limit=100) == [
        uri for uri in kg.loadable if uri > NS + "node04"
    ]


def test_relationship_pages_are_full(kg):
    graph = kg.service.ds.graph(URIRef(GRAPH))
    expected = []
    for i in range(5):
        rel = URIRef(f"{NS}rel{i}")
        if i % 2:
            graph.add((rel, RDF.type, URIRef(NS + "UnmappedRelationship")))
            kg.service.ds.add(
                (
                    URIRef(NS + "UnmappedRelationship"),
                    SAMM.extends,
                    URIRef("urn:samm:sindit.sintef.no:1.0.0#AbstractRelationship"),
                )
            )
        else:
            cls = next(iter(RelationshipURIClassMapping))
            graph.add((rel, RDF.type, cls))
            expected.append(str(rel))

    pages = read_all_pages(
        lambda skip, limit: kg.connector.get_all_relationships(skip=skip, limit=limit)
    )

    assert all(len(page) == LIMIT for page in pages[:-1])
    assert [uri for page in pages for uri in page] == expected


@pytest.mark.parametrize(
    "load_page",
    [
        lambda c, skip, limit: c.load_nodes_by_class(
            str(UNMAPPED), skip=skip, limit=limit
        ),
        lambda c, skip, limit: c.find_node_by_attribute(
            str(UNMAPPED),
            "label",
            "item",
            operator="starts_with",
            skip=skip,
            limit=limit,
        ),
    ],
    ids=["nodes_by_type", "search_by_type"],
)
def test_requested_type_and_loadable_class_may_differ(kg, load_page):
    # node02, node05 and node08 have the requested (unmapped) class and a
    # loadable one
    pages = read_all_pages(lambda skip, limit: load_page(kg.connector, skip, limit))

    assert pages == [[NS + "node02", NS + "node05"], [NS + "node08"]]


def test_listed_node_loads_by_uri_and_as_a_child(kg):
    graph = kg.service.ds.graph(URIRef(GRAPH))
    parent = URIRef(NS + "parent")
    graph.add((parent, RDF.type, GRAPH_MODEL.AbstractAsset))
    graph.add((parent, GRAPH_MODEL.assetProperties, URIRef(NS + "node02")))

    node = kg.connector.load_node_by_uri(NS + "node02")
    child = kg.connector.load_node_by_uri(str(parent), depth=2).assetProperties[0]

    for loaded in [node, child]:
        assert type(loaded) is AbstractAsset
        assert str(loaded.label) == "item 2"


@pytest.mark.parametrize("unmapped_first", [True, False])
@pytest.mark.parametrize(
    "classes",
    [
        [GRAPH_MODEL.AbstractAssetProperty, GRAPH_MODEL.StreamingProperty],
        [GRAPH_MODEL.StreamingProperty, GRAPH_MODEL.AbstractAssetProperty],
    ],
    ids=["general_first", "specific_first"],
)
def test_node_with_several_classes_loads_with_the_most_specific(
    kg, classes, unmapped_first
):
    graph = kg.service.ds.graph(URIRef(GRAPH))
    prop = URIRef(NS + "prop")
    if unmapped_first:
        graph.add((prop, RDF.type, UNMAPPED))
    for cls in classes:
        graph.add((prop, RDF.type, cls))
    graph.add((prop, GRAPH_MODEL.streamingTopic, Literal("sensors/t1")))

    listed = kg.connector.load_nodes_by_class(str(GRAPH_MODEL.StreamingProperty))
    single = kg.connector.load_node_by_uri(str(prop))

    for loaded in [listed[0], single]:
        assert type(loaded) is StreamingProperty
        assert str(loaded.streamingTopic) == "sensors/t1"


def test_unmapped_first_class_does_not_stop_loading():
    g = Graph()
    node, parent = URIRef(NS + "n"), URIRef(NS + "p")
    g.add((node, RDF.type, UNMAPPED))
    g.add((node, RDF.type, GRAPH_MODEL.AbstractAsset))
    g.add((node, RDFS.label, Literal("n")))
    g.add((parent, RDF.type, GRAPH_MODEL.AbstractAsset))
    g.add((parent, GRAPH_MODEL.assetProperties, node))
    # the case of the fix: the first stored class is not mapped
    assert g.value(node, RDF.type) == UNMAPPED

    single = RDFModel.deserialize(
        g, node_uri=node, uri_class_mapping=NodeURIClassMapping
    )[str(node)]
    child = RDFModel.deserialize(
        g, node_uri=parent, uri_class_mapping=NodeURIClassMapping
    )[str(parent)].assetProperties[0]

    for loaded in [single, child]:
        assert type(loaded) is AbstractAsset
        assert str(loaded.label) == "n"
