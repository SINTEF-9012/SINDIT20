"""``update_node`` of a node stored with several classes (B6.4, B3.10's
follow-up).

Before: ``update_node`` took the first class the graph returned for the node.
A PATCH (``POST /kg/node``) of a node with an unmapped class first failed
(422), and one with a general mapped class first was validated against that
model, so the fields of the specific one were refused. Now it uses the class
loading uses (``mapped_class_uri``: a mapped class, the most specific), and
the write is still guarded by that class (B3.8).

The queries run against an in-memory rdflib dataset in place of GraphDB.
"""

import types

import pytest
from rdflib import RDF, RDFS, Dataset, Literal, URIRef

from sindit.knowledge_graph.graph_model import GRAPH_MODEL
from sindit.knowledge_graph.kg_connector import InvalidNode, SINDITKGConnector

GRAPH = "http://sindit.sintef.no/2.0#alice/default"
NODE = URIRef("http://example.org/test#temperature")
# a class of the ontology the class mapping does not know
UNMAPPED = URIRef("urn:samm:sindit.sintef.no:1.0.0#SpecialProperty")
GENERAL = GRAPH_MODEL.AbstractAssetProperty
SPECIFIC = GRAPH_MODEL.StreamingProperty


class InMemoryKGService:
    """Stands in for GraphDB. rdflib returns a node's classes in hash order,
    which changes from one process to the next, so the class lookup answers
    them in the order they were stored (``class_order``), as the cases say."""

    def __init__(self, class_order):
        self.dataset = Dataset(default_union=True)
        self.class_order = [str(c) for c in class_order]
        self.before_update = None

    def graph_query(self, query, accept):
        result = self.dataset.query(query)
        if result.type == "CONSTRUCT":
            return result.graph.serialize(format="turtle")
        if [str(v) for v in result.vars] == ["class"]:
            classes = sorted((str(row[0]) for row in result), key=self._position)
            return "\r\n".join(["class", *classes, ""])
        return result.serialize(format="csv").decode()

    def _position(self, cls):
        if cls in self.class_order:
            return self.class_order.index(cls)
        return len(self.class_order)

    def graph_update(self, update):
        if self.before_update is not None:
            self.before_update()
        self.dataset.update(update)
        return types.SimpleNamespace(ok=True, content="")


def _kg(classes):
    service = InMemoryKGService(classes)
    graph = service.dataset.graph(URIRef(GRAPH))
    for cls in classes:
        graph.add((NODE, RDF.type, cls))
    graph.add((NODE, RDFS.label, Literal("temperature")))
    graph.add((NODE, GRAPH_MODEL.streamingTopic, Literal("sensors/old")))
    return service, graph, SINDITKGConnector(service).for_graph(GRAPH)


@pytest.mark.parametrize(
    "classes",
    [
        [UNMAPPED, SPECIFIC],
        [SPECIFIC, UNMAPPED],
        [GENERAL, SPECIFIC],
        [SPECIFIC, GENERAL],
        [UNMAPPED, GENERAL, SPECIFIC],
    ],
    ids=[
        "unmapped_first",
        "unmapped_last",
        "general_first",
        "specific_first",
        "unmapped_and_general_first",
    ],
)
def test_patch_uses_the_most_specific_mapped_class(classes):
    service, graph, kg = _kg(classes)
    changed = set()

    assert kg.update_node(
        {"uri": str(NODE), "streamingTopic": "sensors/new", "label": "renamed"},
        changed_keys=changed,
    )

    assert [str(o) for o in graph.objects(NODE, GRAPH_MODEL.streamingTopic)] == [
        "sensors/new"
    ]
    assert [str(o) for o in graph.objects(NODE, RDFS.label)] == ["renamed"]
    assert changed == {"streamingTopic", "label"}
    # PATCH does not change the classes
    assert set(graph.objects(NODE, RDF.type)) == set(classes)


def test_the_lookup_answers_the_classes_in_stored_order():
    for classes in [[UNMAPPED, SPECIFIC], [GENERAL, SPECIFIC], [SPECIFIC, GENERAL]]:
        _, _, kg = _kg(classes)
        assert kg.stored_classes(str(NODE)) == {str(c) for c in classes}
        assert kg._stored_class(str(NODE)) == str(classes[0])


def test_a_node_of_unmapped_classes_only_is_not_updated():
    service, graph, kg = _kg([UNMAPPED])

    with pytest.raises(InvalidNode):
        kg.update_node({"uri": str(NODE), "label": "renamed"})

    assert [str(o) for o in graph.objects(NODE, RDFS.label)] == ["temperature"]


def test_the_write_is_guarded_by_the_class_chosen():
    """B3.8's guard: the node lost the class the update was resolved with
    (here the specific one, the general one stays) before the update ran:
    nothing is deleted or inserted."""
    service, graph, kg = _kg([GENERAL, SPECIFIC])
    service.before_update = lambda: graph.remove((NODE, RDF.type, SPECIFIC))

    kg.update_node({"uri": str(NODE), "streamingTopic": "sensors/new"})

    assert [str(o) for o in graph.objects(NODE, GRAPH_MODEL.streamingTopic)] == [
        "sensors/old"
    ]
