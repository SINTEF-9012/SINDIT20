"""Node values and PATCH details (B3.9: BE-56, BE-59).

Before:
- ``RDFModel.reverse_to_type`` matched the data type by substring and used
  ``bool(text)``, so a property value "false" with the data type xsd:boolean
  was stored as true; an integer type truncated 2.5 to 2; and members of a
  JSON value that were lists became Python's repr text;
- ``label`` was added to a model's mapping only when the first instance of
  the class was created, so after a restart ``update_node`` ignored a new
  label until then.

The route tests of B3.9 (BE-34, BE-58) are in test_workspace_isolation.py.
"""

import json
import subprocess
import sys
import types
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from rdflib import RDFS, XSD, Dataset, Literal, URIRef

from sindit.common.semantic_knowledge_graph.rdf_model import RDFModel, URIRefNode
from sindit.connectors.connector import Property
from sindit.knowledge_graph.graph_model import (
    GRAPH_MODEL,
    NodeURIClassMapping,
    StreamingProperty,
)
import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.knowledge_graph.relationship_model import RelationshipURIClassMapping

GRAPH = "http://sindit.sintef.no/2.0#alice/default"
PROPERTY = "http://example.org/test#prediction"


@pytest.fixture(autouse=True)
def query_files(monkeypatch):
    """The query templates are read relative to the package directory."""
    monkeypatch.chdir(Path(kg_connector_module.__file__).parents[1])


class InMemoryKGService:
    """Stands in for GraphDB (as in test_background_writes.py)."""

    def __init__(self):
        self.dataset = Dataset(default_union=True)

    def graph_query(self, query, accept):
        result = self.dataset.query(query)
        if result.type == "CONSTRUCT":
            return result.graph.serialize(format="turtle")
        return result.serialize(format="csv").decode()

    def graph_update(self, update):
        self.dataset.update(update)
        return types.SimpleNamespace(ok=True, content="")


class ValueProperty(Property):
    def __init__(self, kg):
        self.uri = PROPERTY
        self.kg_connector = kg

    def update_value(self, connector, **kwargs):
        pass

    def attach(self, connector):
        pass


@pytest.mark.parametrize(
    "value, data_type, expected",
    [
        ("false", XSD.boolean, False),
        ("False", XSD.boolean, False),
        ("0", XSD.boolean, False),
        ("true", XSD.boolean, True),
        (0, XSD.boolean, False),
        ("12", XSD.integer, 12),
        ("12.0", XSD.integer, 12),
        (12.0, XSD.integer, 12),
        ("2.5", XSD.float, 2.5),
        ("2.5", XSD.double, 2.5),
        (7, XSD.string, "7"),
        (
            "2026-12-07T10:00:00+00:00",
            XSD.dateTimeStamp,
            datetime(2026, 12, 7, 10, tzinfo=timezone.utc),
        ),
        ('{"a": 1}', dict, {"a": 1}),
        ("12", int, 12),
        ("9007199254740993.0", XSD.integer, 9007199254740993),
        (Decimal("12.00"), XSD.integer, 12),
        (1, XSD.boolean, True),
        # The integer a float holds, not its shortest text (round 2).
        (1e23, XSD.integer, int(1e23)),
        # Zero with any exponent is zero (round 3).
        ("0e4000", XSD.integer, 0),
        ("-0.0e-5", XSD.integer, 0),
        ("2026-12-07T10:00:00", XSD.dateTime, datetime(2026, 12, 7, 10)),
    ],
)
def test_values_convert_to_the_exact_data_type(value, data_type, expected):
    hint = data_type if isinstance(data_type, type) else str(data_type)
    converted = RDFModel.reverse_to_type(value, hint)
    assert converted == expected
    assert type(converted) is type(expected)


@pytest.mark.parametrize(
    "value, data_type, expected",
    [
        # A fraction is not truncated to an integer.
        (2.5, XSD.integer, "2.5"),
        ("2.5", XSD.integer, "2.5"),
        (Decimal("2.5"), XSD.integer, "2.5"),
        ("maybe", XSD.boolean, "maybe"),
        # No truthiness: SQL NULL and 2 are no booleans.
        (None, XSD.boolean, "None"),
        (2, XSD.boolean, "2"),
        (2**40, XSD.int, str(2**40)),
        # No huge integer is built from a short text (round 2).
        ("1e999999999", XSD.integer, "1e999999999"),
        (float("inf"), XSD.integer, "inf"),
        # A dateTimeStamp needs a time zone.
        ("2026-12-07T10:00:00", XSD.dateTimeStamp, "2026-12-07T10:00:00"),
        # Other types are not matched by a part of their URI.
        ("12", XSD.nonNegativeInteger, "12"),
        ("12", "http://example.org/types#interval", "12"),
        (12, None, "12"),
    ],
)
def test_values_that_do_not_convert_stay_text(value, data_type, expected):
    hint = None if data_type is None else str(data_type)
    assert RDFModel.reverse_to_type(value, hint) == expected


@pytest.mark.parametrize("data_type", [XSD.boolean, XSD.string, None])
def test_json_structures_stay_json(data_type):
    hint = None if data_type is None else str(data_type)
    assert RDFModel.reverse_to_type([0.1, "a"], hint) == [0.1, "a"]
    assert RDFModel.reverse_to_type({"b": [1]}, hint) == {"b": [1]}


def _kg_with_property(data_type):
    service = InMemoryKGService()
    kg = SINDITKGConnector(service).for_graph(GRAPH)
    kg.save_node(
        StreamingProperty(
            uri=PROPERTY,
            label="prediction",
            propertyValue="1",
            propertyDataType=URIRefNode(uri=str(data_type)),
        )
    )
    return service, kg


def _stored(service, predicate=GRAPH_MODEL.propertyValue):
    graph = service.dataset.graph(URIRef(GRAPH))
    return list(graph.objects(URIRef(PROPERTY), predicate))


def _stored_values(service):
    return [str(o) for o in _stored(service)]


def test_a_model_output_is_stored_with_its_members_converted():
    """BE-56's case: a model returns {"ok": "false", "scores": [0.1]} for a
    boolean property; the KG stored ok as true and scores as text."""
    service, kg = _kg_with_property(XSD.boolean)

    ValueProperty(kg).update_property_value_to_kg(
        PROPERTY, {"ok": "false", "scores": [0.1]}, "2026-12-07"
    )

    [stored] = _stored_values(service)
    assert json.loads(stored) == {"ok": False, "scores": [0.1]}


def test_dates_in_a_json_value_are_stored_as_iso_text():
    """Round 1, finding 3: a date member made the write fail, so neither the
    value nor its time were stored."""
    service, kg = _kg_with_property(XSD.dateTime)

    ValueProperty(kg).update_property_value_to_kg(
        PROPERTY, {"at": "2026-12-07T10:00:00Z", "n": Decimal("1.5")}, "2026-12-07"
    )

    [stored] = _stored_values(service)
    assert json.loads(stored) == {"at": "2026-12-07T10:00:00+00:00", "n": "1.5"}
    assert [str(t) for t in _stored(service, GRAPH_MODEL.propertyValueTimestamp)] == [
        "2026-12-07"
    ]


@pytest.mark.parametrize(
    "data_type, value, lexical",
    [
        (XSD.double, "2.5", "2.5"),
        (XSD.int, "12", "12"),
        (XSD.boolean, "False", "false"),
        (XSD.dateTime, "2026-12-07T10:00:00", "2026-12-07T10:00:00"),
    ],
)
def test_a_value_is_stored_with_its_declared_data_type(data_type, value, lexical):
    """Round 1, finding 4: an xsd:double was written as xsd:float, an
    xsd:dateTime as xsd:dateTimeStamp."""
    service, kg = _kg_with_property(data_type)

    ValueProperty(kg).update_property_value_to_kg(PROPERTY, value, "2026-12-07")

    assert _stored(service) == [Literal(lexical, datatype=data_type)]


def test_a_value_that_does_not_convert_is_stored_as_text():
    service, kg = _kg_with_property(XSD.integer)

    ValueProperty(kg).update_property_value_to_kg(PROPERTY, "2.5", "2026-12-07")

    assert _stored(service) == [Literal("2.5", datatype=XSD.string)]


def test_a_list_value_is_stored_as_json():
    service, kg = _kg_with_property(XSD.string)

    ValueProperty(kg).update_property_value_to_kg(PROPERTY, ["a", 1], "2026-12-07")

    [stored] = _stored_values(service)
    assert json.loads(stored) == ["a", 1]


def test_every_model_maps_label_before_an_instance_exists():
    """BE-59: checked in a new process, where no model has been created."""
    script = """
from sindit.knowledge_graph.graph_model import NodeURIClassMapping
from sindit.knowledge_graph.relationship_model import RelationshipURIClassMapping
from rdflib import RDFS
classes = [*NodeURIClassMapping.values(), *RelationshipURIClassMapping.values()]
missing = [c.__name__ for c in classes if c.mapping.get("label") != RDFS.label]
assert not missing, missing
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=120)
    # And here, whatever other tests created.
    for cls in [*NodeURIClassMapping.values(), *RelationshipURIClassMapping.values()]:
        assert cls.mapping["label"] == RDFS.label


def test_a_label_update_applies_in_a_new_process():
    """BE-59: after a restart, renaming an asset with ``update_node`` (no
    asset created in the process yet) changed nothing."""
    script = """
import types
from rdflib import RDF, RDFS, Dataset, Literal, URIRef
from sindit.knowledge_graph.graph_model import AbstractAsset
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

GRAPH = "http://sindit.sintef.no/2.0#alice/default"
ASSET = URIRef("http://example.org/test#machine")


class Service:
    def __init__(self):
        self.dataset = Dataset(default_union=True)

    def graph_query(self, query, accept):
        result = self.dataset.query(query)
        if result.type == "CONSTRUCT":
            return result.graph.serialize(format="turtle")
        return result.serialize(format="csv").decode()

    def graph_update(self, update):
        self.dataset.update(update)
        return types.SimpleNamespace(ok=True, content="")


service = Service()
graph = service.dataset.graph(URIRef(GRAPH))
graph.add((ASSET, RDF.type, AbstractAsset.CLASS_URI))
graph.add((ASSET, RDFS.label, Literal("old")))
kg = SINDITKGConnector(service).for_graph(GRAPH)
kg.update_node({"uri": str(ASSET), "label": "renamed"})
labels = sorted(str(o) for o in graph.objects(ASSET, RDFS.label))
assert labels == ["renamed"], labels
"""
    subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        timeout=120,
        cwd=Path(kg_connector_module.__file__).parents[1],
    )
