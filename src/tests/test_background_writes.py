"""Background writers and PATCH change only their own triples (B3.8:
BE-23, BE-35, BE-36, and finding #13 on !6).

Before:
- a property value write (MQTT, InfluxDB, PostgreSQL, AI inference) loaded
  the whole node, set its value and saved the whole node back, so a user
  edit made between the load and the save was reverted; a dataspace's status
  write did the same, and could drop a node just published;
- PATCH (``update_node``) inserted every triple of an embedded node, so a
  referenced property got a second label and a second class;
- PATCH deleted the old values it had read before the update, so a value
  written in between survived next to the new one;
- PATCH checked the node's class only before inserting, so a stale PATCH
  deleted values of a node replaced at the same URI with another class.

The ``SINDITKGConnector`` runs its SPARQL on an in-memory rdflib dataset (as
in test_workspace_isolation.py); a hook lets another writer act between a
writer's read and its update.
"""

import types
from pathlib import Path

import pytest
from rdflib import RDF, RDFS, XSD, BNode, Dataset, URIRef

from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.connectors.connector import Property
from sindit.dataspace.connector_dataspace import DataspaceConnector
from sindit.knowledge_graph.dataspace_model import DataspaceManagement
from sindit.knowledge_graph.graph_model import (
    GRAPH_MODEL,
    AbstractAsset,
    StreamingProperty,
)
import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

EX = "http://example.org/test#"
GRAPH = "http://sindit.sintef.no/2.0#alice/default"
PROPERTY = EX + "temperature"
ASSET = EX + "machine"
DATASPACE = EX + "dataspace"


@pytest.fixture(autouse=True)
def query_files(monkeypatch):
    """The query templates are read relative to the package directory."""
    monkeypatch.chdir(Path(kg_connector_module.__file__).parents[1])


class InMemoryKGService:
    """Stands in for GraphDB. ``before_update``, when set, runs once before
    the next update, as another writer would."""

    def __init__(self):
        self.dataset = Dataset(default_union=True)
        self.before_update = None

    def graph_query(self, query, accept):
        result = self.dataset.query(query)
        if result.type == "CONSTRUCT":
            return result.graph.serialize(format="turtle")
        return result.serialize(format="csv").decode()

    def graph_update(self, update):
        hook, self.before_update = self.before_update, None
        if hook is not None:
            hook()
        self.dataset.update(update)
        return types.SimpleNamespace(ok=True, content="")


class ValueProperty(Property):
    """A property that only writes values, as the connector properties do."""

    def __init__(self, kg):
        self.uri = PROPERTY
        self.kg_connector = kg

    def update_value(self, connector, **kwargs):
        pass

    def attach(self, connector):
        pass


def _kg():
    service = InMemoryKGService()
    return service, SINDITKGConnector(service).for_graph(GRAPH)


def _objects(service, subject, predicate):
    graph = service.dataset.graph(URIRef(GRAPH))
    if not isinstance(subject, BNode):
        subject = URIRef(subject)
    return sorted(str(o) for o in graph.objects(subject, predicate))


def _property(kg, **fields):
    kg.save_node(
        StreamingProperty(
            uri=PROPERTY,
            label="temperature",
            propertyValue="1",
            streamingTopic="line-1/temperature",
            **fields,
        )
    )


def test_a_user_edit_between_a_value_read_and_write_survives():
    """BE-23: the edit made after the writer loaded the node is kept."""
    service, kg = _kg()
    _property(kg)
    # The value writer has loaded the node; the user renames it before the
    # writer's update.
    service.before_update = lambda: kg.update_node(
        {"uri": PROPERTY, "label": "renamed"}
    )

    ValueProperty(kg).update_property_value_to_kg(PROPERTY, "2", "2026-12-07")

    assert _objects(service, PROPERTY, RDFS.label) == ["renamed"]
    assert _objects(service, PROPERTY, GRAPH_MODEL.propertyValue) == ["2"]
    assert _objects(service, PROPERTY, GRAPH_MODEL.streamingTopic) == [
        "line-1/temperature"
    ]


def test_a_value_write_does_not_recreate_a_deleted_property():
    service, kg = _kg()
    _property(kg)
    service.before_update = lambda: kg.delete_node(PROPERTY)

    ValueProperty(kg).update_property_value_to_kg(PROPERTY, "2", "2026-12-07")

    graph = service.dataset.graph(URIRef(GRAPH))
    assert list(graph.triples((URIRef(PROPERTY), None, None))) == []


def test_a_value_converted_with_a_replaced_data_type_is_not_written():
    """The value was converted with the data type stored when it was read;
    if a PATCH changed the type before the write, the value is not stored
    under the new type (it would read back wrongly)."""
    service, kg = _kg()
    _property(kg, propertyDataType=URIRefNode(uri=str(XSD.integer)))
    service.before_update = lambda: kg.update_node(
        {"uri": PROPERTY, "propertyDataType": {"uri": str(XSD.string)}}
    )

    ValueProperty(kg).update_property_value_to_kg(PROPERTY, "0012", "2026-12-07")

    assert _objects(service, PROPERTY, GRAPH_MODEL.propertyDataType) == [
        str(XSD.string)
    ]
    assert _objects(service, PROPERTY, GRAPH_MODEL.propertyValue) == ["1"]


def test_a_value_is_not_written_once_a_data_type_is_set():
    service, kg = _kg()
    _property(kg)
    service.before_update = lambda: kg.update_node(
        {"uri": PROPERTY, "propertyDataType": {"uri": str(XSD.integer)}}
    )

    ValueProperty(kg).update_property_value_to_kg(PROPERTY, "0012", "2026-12-07")

    assert _objects(service, PROPERTY, GRAPH_MODEL.propertyValue) == ["1"]


def test_a_value_is_written_with_the_stored_data_type():
    service, kg = _kg()
    _property(kg, propertyDataType=URIRefNode(uri=str(XSD.integer)))

    ValueProperty(kg).update_property_value_to_kg(PROPERTY, "0012", "2026-12-07")

    assert _objects(service, PROPERTY, GRAPH_MODEL.propertyValue) == ["12"]
    assert _objects(service, PROPERTY, GRAPH_MODEL.propertyValueTimestamp) == [
        "2026-12-07"
    ]


def _dataspace(kg, **fields):
    kg.save_node(
        DataspaceManagement(
            uri=DATASPACE,
            endpoint="http://edc.example.org",
            isActive=True,
            **fields,
        )
    )


def test_a_dataspace_status_write_keeps_a_node_published_meanwhile():
    """BE-23: the status write does not put back the list it read."""
    service, kg = _kg()
    _dataspace(kg, dataspaceAssets=[URIRefNode(uri=ASSET)])
    connector = DataspaceConnector.__new__(DataspaceConnector)
    connector.uri = DATASPACE
    connector.kg_connector = kg
    published = EX + "published-meanwhile"

    def publish():
        kg.add_node_values(
            DataspaceManagement(
                uri=DATASPACE, dataspaceAssets=[URIRefNode(uri=published)]
            ),
            ["dataspaceAssets"],
        )

    # The status writer has read what it needs; the publish lands before its
    # update.
    service.before_update = publish
    connector.update_connection_status(False)

    assert _objects(service, DATASPACE, GRAPH_MODEL.dataspaceAssets) == [
        ASSET,
        published,
    ]
    assert _objects(service, DATASPACE, GRAPH_MODEL.isActive) == ["false"]


def test_a_patch_of_an_embedded_reference_leaves_one_label_and_class():
    """BE-35: an embedded node in PATCH is a reference; its own triples are
    managed by its own saves."""
    service, kg = _kg()
    _property(kg)
    kg.save_node(AbstractAsset(uri=ASSET, label="machine"))

    kg.update_node(
        {"uri": ASSET, "assetProperties": [{"uri": PROPERTY, "label": "other"}]}
    )

    assert _objects(service, ASSET, GRAPH_MODEL.assetProperties) == [PROPERTY]
    assert _objects(service, PROPERTY, RDFS.label) == ["temperature"]
    assert _objects(service, PROPERTY, RDF.type) == [str(StreamingProperty.CLASS_URI)]
    assert isinstance(kg.load_node_by_uri(PROPERTY), StreamingProperty)


def test_a_patch_keeps_an_embedded_node_without_uri():
    """A nested node without a uri belongs to the node: its triples are
    written with the link."""
    service, kg = _kg()
    kg.save_node(AbstractAsset(uri=ASSET, label="machine"))

    kg.update_node(
        {"uri": ASSET, "assetProperties": [{"label": "inline", "propertyValue": "3"}]}
    )

    (child,) = service.dataset.graph(URIRef(GRAPH)).objects(
        URIRef(ASSET), GRAPH_MODEL.assetProperties
    )
    assert _objects(service, child, RDFS.label) == ["inline"]
    assert _objects(service, child, GRAPH_MODEL.propertyValue) == ["3"]


def test_a_value_written_while_a_patch_runs_leaves_one_value():
    """BE-36 (and the B2.6 follow-up): a PATCH and a background value write
    of the same node race; the node keeps exactly one value."""
    service, kg = _kg()
    _property(kg)
    # The PATCH has read the stored node; the background write lands before
    # the PATCH's update.
    service.before_update = lambda: ValueProperty(kg).update_property_value_to_kg(
        PROPERTY, "from-mqtt", "2026-12-07"
    )

    kg.update_node({"uri": PROPERTY, "propertyValue": "from-user"})

    assert _objects(service, PROPERTY, GRAPH_MODEL.propertyValue) == ["from-user"]


def test_a_clear_while_a_value_is_written_leaves_no_value():
    service, kg = _kg()
    _property(kg)
    service.before_update = lambda: ValueProperty(kg).update_property_value_to_kg(
        PROPERTY, "from-mqtt", "2026-12-07"
    )

    kg.update_node({"uri": PROPERTY, "propertyValue": None})

    assert _objects(service, PROPERTY, GRAPH_MODEL.propertyValue) == []


def test_a_stale_patch_leaves_a_replacement_of_another_class_intact():
    """Finding #13 on !6: the node is replaced at the same URI with another
    class (same label) after the PATCH looked up its class; the PATCH
    neither deletes nor inserts anything."""
    service, kg = _kg()
    _property(kg)

    def replace():
        kg.delete_node(PROPERTY)
        kg.save_node(AbstractAsset(uri=PROPERTY, label="temperature"))

    service.before_update = replace
    kg.update_node({"uri": PROPERTY, "label": "temperature", "propertyValue": "9"})

    assert _objects(service, PROPERTY, RDFS.label) == ["temperature"]
    assert _objects(service, PROPERTY, RDF.type) == [str(AbstractAsset.CLASS_URI)]
    assert _objects(service, PROPERTY, GRAPH_MODEL.propertyValue) == []
