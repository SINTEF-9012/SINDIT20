"""The class checks of a save of a node stored with several classes (B6.10,
B6.4's follow-up).

Before: ``save_node(overwrite=True)`` and the create-only ``NodeExists``
(``replaceable``) compared the body's class with the first class the graph
returned for the node, so the answer depended on the store's order: a
replace of a node as the class it is loaded as could be refused (409), and
one as another class could go through. Now they use the class loading uses
(``most_specific_mapped_class``), as ``update_node`` does (B6.4); X-01 and
decision 3 are unchanged (create-only, 409, ``replaceable`` false for a node
of another class).

The queries run against an in-memory rdflib dataset in place of GraphDB.
"""

import pytest
from rdflib import RDF, RDFS, URIRef

from sindit.knowledge_graph.graph_model import (
    AbstractAssetProperty,
    StreamingProperty,
    TimeseriesProperty,
)
from sindit.knowledge_graph.kg_connector import NodeExists
from sindit.knowledge_graph.relationship_model import ConnectedToRelationship
from tests.test_update_node_classes import (
    GENERAL,
    NODE,
    OTHER,
    SPECIFIC,
    UNMAPPED,
    _kg,
)


def _body(model):
    return model(uri=NODE, label="replaced")


def _assert_unchanged(graph, classes):
    assert set(graph.objects(NODE, RDF.type)) == set(classes)
    assert [str(o) for o in graph.objects(NODE, RDFS.label)] == ["temperature"]


def _assert_replaced(graph, model):
    assert set(graph.objects(NODE, RDF.type)) == {model.CLASS_URI}
    assert [str(o) for o in graph.objects(NODE, RDFS.label)] == ["replaced"]


# (stored classes, the class loading uses, a mapped class it is not); the
# stand-in store answers the classes in the order given
# (``test_the_lookup_answers_the_classes_in_stored_order``)
CASES = [
    ([GENERAL, SPECIFIC], StreamingProperty, AbstractAssetProperty),
    ([SPECIFIC, GENERAL], StreamingProperty, AbstractAssetProperty),
    # unrelated: the smallest IRI
    ([SPECIFIC, OTHER], StreamingProperty, TimeseriesProperty),
    ([OTHER, SPECIFIC], StreamingProperty, TimeseriesProperty),
    ([UNMAPPED, SPECIFIC], StreamingProperty, AbstractAssetProperty),
    ([SPECIFIC, UNMAPPED], StreamingProperty, AbstractAssetProperty),
]
IDS = [
    "general_first",
    "specific_first",
    "unrelated_chosen_first",
    "unrelated_chosen_last",
    "unmapped_first",
    "unmapped_last",
]


@pytest.mark.parametrize("classes,chosen,other", CASES, ids=IDS)
def test_overwrite_as_the_class_loading_uses_replaces_the_node(classes, chosen, other):
    _, graph, kg = _kg(classes)

    assert kg.save_node(_body(chosen), overwrite=True)

    _assert_replaced(graph, chosen)


@pytest.mark.parametrize("classes,chosen,other", CASES, ids=IDS)
def test_overwrite_as_another_class_is_refused(classes, chosen, other):
    _, graph, kg = _kg(classes)

    with pytest.raises(NodeExists) as refused:
        kg.save_node(_body(other), overwrite=True)

    assert refused.value.replaceable is False
    assert refused.value.uris == [str(NODE)]
    _assert_unchanged(graph, classes)


@pytest.mark.parametrize("classes,chosen,other", CASES, ids=IDS)
def test_create_only_tells_whether_overwrite_would_replace(classes, chosen, other):
    _, graph, kg = _kg(classes)

    with pytest.raises(NodeExists) as same_class:
        kg.save_node(_body(chosen), overwrite=False)
    with pytest.raises(NodeExists) as other_class:
        kg.check_new(_body(other))

    assert same_class.value.replaceable is True
    assert other_class.value.replaceable is False
    _assert_unchanged(graph, classes)


def test_a_node_of_unmapped_classes_only_is_of_another_class():
    _, graph, kg = _kg([UNMAPPED])

    with pytest.raises(NodeExists) as refused:
        kg.save_node(_body(StreamingProperty), overwrite=True)

    assert refused.value.replaceable is False
    _assert_unchanged(graph, [UNMAPPED])


@pytest.mark.parametrize(
    "classes", [[UNMAPPED, "rel"], ["rel", UNMAPPED]], ids=["one", "other"]
)
def test_a_relationship_is_checked_with_its_own_mapping(classes):
    """``POST /kg/relationship`` saves with overwrite: a relationship's
    class is chosen from the relationship mapping too."""
    rel = ConnectedToRelationship.CLASS_URI
    classes = [rel if c == "rel" else c for c in classes]
    _, graph, kg = _kg(classes)

    assert kg.save_node(
        ConnectedToRelationship(uri=NODE, label="replaced"), overwrite=True
    )

    _assert_replaced(graph, ConnectedToRelationship)


def test_a_node_without_a_class_is_replaceable():
    _, graph, kg = _kg([])

    with pytest.raises(NodeExists) as taken:
        kg.check_new(_body(StreamingProperty))

    assert taken.value.replaceable is True
    assert kg.save_node(_body(StreamingProperty), overwrite=True)
    _assert_replaced(graph, StreamingProperty)


def test_the_stored_class_is_the_one_loading_uses():
    for classes in [[GENERAL, SPECIFIC], [SPECIFIC, GENERAL], [OTHER, SPECIFIC]]:
        _, _, kg = _kg(classes)
        assert kg._stored_class(str(NODE)) == str(SPECIFIC)
    _, _, kg = _kg([URIRef("urn:example:b"), URIRef("urn:example:a")])
    assert kg._stored_class(str(NODE)) == "urn:example:a"
