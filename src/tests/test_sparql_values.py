"""Values placed into SPARQL are validated (IRIs) or escaped (literals).

Before this fix, node URIs, type URIs, attribute names and values, the unit
search term and the unit URI were pasted into SPARQL templates as they were,
and advanced search pasted a free-form ``filtering_condition`` into FILTER(...).
A caller could close the IRI or the literal and add their own graph patterns,
for example to read or probe other workspaces' named graphs (BE-03). The unit
search lower-cased the stored labels but not the search term (BE-62).

The connector tests run the real query templates against an in-memory rdflib
dataset in place of GraphDB.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from rdflib import RDF, RDFS, BNode, Dataset, Literal, Namespace, URIRef

import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.knowledge_graph.graph_model import (
    GRAPH_MODEL,
    AbstractAsset,
    AbstractAssetProperty,
)
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.knowledge_graph.sparql_values import (
    InvalidSparqlValue,
    SearchOperator,
    fill_template,
    sparql_filter,
    sparql_int,
    sparql_iri,
    sparql_literal,
    sparql_term,
    sparql_value,
)

SAMM = Namespace("urn:samm:org.eclipse.esmf.samm:meta-model:2.1.0#")
UNIT = Namespace("urn:samm:org.eclipse.esmf.samm:unit:2.1.0#")
NS = "http://sindit.sintef.no/2.0#"
TRICKY = 'He said "hi" \\ back\nand left'
# TRICKY as a client writes it in SPARQL syntax
TRICKY_SPARQL = '"He said \\"hi\\" \\\\ back\\nand left"'
# a multi-line text whose second line looks like a SPARQL prologue
PROLOGUE_TEXT = "first line\nPREFIX x: <http://x/> DROP ALL ;\nlast line"


class InMemoryKG:
    """SemanticKGPersistenceService stand-in that runs queries with rdflib."""

    def __init__(self):
        self.ds = Dataset()
        self.queries = []

    def graph_query(self, query, accept_content):
        self.queries.append(query)
        result = self.ds.query(query)
        if accept_content == "text/csv":
            return result.serialize(format="csv").decode()
        return result.graph.serialize(format="turtle")

    def graph_update(self, update):
        self.queries.append(update)
        self.ds.update(update)
        return SimpleNamespace(ok=True, content="")


@pytest.fixture
def kg(monkeypatch):
    # query templates are opened relative to the package directory
    monkeypatch.chdir(Path(kg_connector_module.__file__).parents[1])
    service = InMemoryKG()
    connector = SINDITKGConnector(service)
    connector.set_graph_uri(NS + "workspace-a")
    return SimpleNamespace(service=service, connector=connector)


def add_unit(service, name, label):
    unit = UNIT[name]
    service.ds.add((unit, RDF.type, SAMM.Unit))
    service.ds.add((unit, SAMM.preferredName, Literal(label)))
    service.ds.add((unit, SAMM.symbol, Literal(name)))
    return unit


def add_asset(service, name, graph=NS + "workspace-a", label=None, **values):
    node = URIRef(NS + name)
    g = service.ds.graph(URIRef(graph))
    g.add((node, RDF.type, GRAPH_MODEL.AbstractAsset))
    g.add((node, RDFS.label, Literal(label or name)))
    for key, value in values.items():
        g.add((node, GRAPH_MODEL[key], value))
    return str(node)


# --- helpers -----------------------------------------------------------------


@pytest.mark.parametrize(
    "iri",
    [
        "http://sindit.sintef.no/2.0#asset",
        "urn:samm:org.eclipse.esmf.samm:unit:2.1.0#degreeCelsius",
        "https://example.org/a/b?c=d&e=%20f",
    ],
)
def test_valid_iris_are_bracketed(iri):
    assert sparql_iri(iri) == f"<{iri}>"
    assert sparql_iri(URIRef(iri)) == f"<{iri}>"


@pytest.mark.parametrize(
    "value",
    [
        "http://x/a> . ?s ?p ?o . <http://x/b",
        "http://x/a b",
        "http://x/a\tb",
        "http://x/a\nb",
        "http://x/a b",
        'http://x/a"b',
        "http://x/{a}",
        "http://x/a|b",
        "http://x/a^b",
        "http://x/a`b",
        "http://x/a\\u003E",
        "http://x/a\x7fb",
        "http://x/a\x85b",
        "http://x/%zz",
        "http://x/a%2",
        "https://[not-ip]/unit",
        "https://a@b@host/unit",
        "http://x/a[1]",
        "http://host:80a/x",
        "http://x/<a",
        "relative/path",
        "",
        None,
    ],
)
def test_unsafe_or_relative_iris_are_rejected(value):
    with pytest.raises(InvalidSparqlValue):
        sparql_iri(value)


def test_percent_escapes_and_unicode_are_allowed():
    assert sparql_iri("http://x/a%20b%C3%A6") == "<http://x/a%20b%C3%A6>"
    assert sparql_iri("https://[::1]:8080/x") == "<https://[::1]:8080/x>"
    assert sparql_iri("https://[v1.a]/unit") == "<https://[v1.a]/unit>"
    assert sparql_iri("https://[V1.a]/unit") == "<https://[V1.a]/unit>"
    assert sparql_iri("https://user:pw@host/x") == "<https://user:pw@host/x>"
    assert sparql_iri("urn:x:målestasjon") == "<urn:x:målestasjon>"


def test_rdf_terms_are_checked():
    assert sparql_term(Literal("a", lang="en")) == '"a"@en'
    assert sparql_term(Literal(5)) == (
        '"5"^^<http://www.w3.org/2001/XMLSchema#integer>'
    )
    assert sparql_term(URIRef("http://x/a")) == "<http://x/a>"
    for bad in [
        URIRef("relative"),
        URIRef("http://x/a\nb"),
        Literal("x", datatype=URIRef("http://x/t\nb")),
        "plain string",
    ]:
        with pytest.raises(InvalidSparqlValue):
            sparql_term(bad)


def test_literals_are_escaped():
    assert sparql_literal(TRICKY) == '"He said \\"hi\\" \\\\ back\\nand left"'
    assert sparql_literal("x", lang="en-GB") == '"x"@en-GB'
    assert (
        sparql_literal("1", datatype="http://www.w3.org/2001/XMLSchema#int")
        == '"1"^^<http://www.w3.org/2001/XMLSchema#int>'
    )
    with pytest.raises(InvalidSparqlValue):
        sparql_literal("x", lang="en } ?s ?p ?o {")


@pytest.mark.parametrize(
    "value, term",
    [
        ("10", '"10"^^<http://www.w3.org/2001/XMLSchema#integer>'),
        ("7.5", '"7.5"^^<http://www.w3.org/2001/XMLSchema#decimal>'),
        ('"7.847"^^xsd:float', '"7.847"^^<http://www.w3.org/2001/XMLSchema#float>'),
        ('"hello"@en', '"hello"@en'),
        ("'hello'", '"hello"'),
        ("²", '"²"'),
        ('"} } ?s ?p ?o', '"\\"} } ?s ?p ?o"'),
        ('"a"^^<http://x/t>', '"a"^^<http://x/t>'),
        ('"a\\"b"', '"a\\"b"'),
        ("'it\\'s'@en", '"it\'s"@en'),
        ('"a"b"', '"\\"a\\"b\\""'),
        ('"a\\qb"', '"\\"a\\\\qb\\""'),
        ('"\\u0041"@en', '"A"@en'),
        ('"\\U0001F600"', '"\U0001F600"'),
    ],
)
def test_search_values_become_one_term(value, term):
    assert sparql_value(value) == term


def test_typed_value_with_unsafe_datatype_or_code_point_is_rejected():
    with pytest.raises(InvalidSparqlValue):
        sparql_value('"a"^^<http://x/t {>')
    with pytest.raises(InvalidSparqlValue):
        sparql_value('"\\uD800"')


def test_offsets_must_be_non_negative_integers():
    assert sparql_int(0) == "0"
    assert sparql_int("25") == "25"
    for bad in [-1, "1; DROP ALL", 1.5, True, None]:
        with pytest.raises(InvalidSparqlValue):
            sparql_int(bad)


def test_template_is_filled_in_one_pass():
    template = "A [first] B [second] C [unknown]"
    filled = fill_template(template, first='"[second]"', second="<http://x/b>")
    assert filled == 'A "[second]" B <http://x/b> C [unknown]'


def test_only_the_fixed_operators_are_accepted():
    assert {op.value for op in SearchOperator} == {
        "eq",
        "ne",
        "lt",
        "le",
        "gt",
        "ge",
        "contains",
        "starts_with",
        "ends_with",
    }
    assert (
        sparql_filter("value", "gt", "10")
        == 'FILTER(?value > "10"^^<http://www.w3.org/2001/XMLSchema#integer>)'
    )
    assert sparql_filter("value", "contains", 'a"b') == (
        'FILTER(CONTAINS(STR(?value), "a\\"b"))'
    )
    for bad in ["?value > 10", "> 10", "regex", "", None]:
        with pytest.raises(InvalidSparqlValue):
            sparql_filter("value", bad, "10")


# --- connector: IRIs are rejected before any query is sent ---------------------

BAD_IRIS = [
    "http://x/a> ?p ?o } GRAPH ?g { ?s ?p ?o",
    "http://x/a b",
    "http://x/a\nb",
    "http://x/a\x7fb",
    "http://x/%zz",
    "https://[not-ip]/unit",
    "https://a@b@host/unit",
]


@pytest.mark.parametrize("bad", BAD_IRIS)
@pytest.mark.parametrize(
    "call",
    [
        lambda c, bad: c.get_unit_by_uri(bad),
        lambda c, bad: c.load_node_by_uri(bad),
        lambda c, bad: c.delete_node(bad),
        lambda c, bad: c.get_relationships_by_node(bad),
        lambda c, bad: c.load_nodes_by_class(bad),
        lambda c, bad: c.update_node({"uri": bad, "label": "x"}),
        lambda c, bad: c.find_node_by_attribute(bad, "label", "x"),
        lambda c, bad: c.find_node_by_attribute(None, None, bad, is_value_uri=True),
        lambda c, bad: c.find_node_by_attribute(None, "a> ?b", "x"),
    ],
    ids=[
        "unit",
        "load",
        "delete",
        "relationships",
        "by_class",
        "update",
        "type_uri",
        "value_uri",
        "attribute",
    ],
)
def test_unsafe_iris_never_reach_the_store(kg, call, bad):
    with pytest.raises(InvalidSparqlValue):
        call(kg.connector, bad)
    assert kg.service.queries == []


def test_unsafe_graph_uri_is_rejected(kg):
    for bad in ["http://x/g> { ?s ?p ?o", "ws a", "ws\nb"]:
        with pytest.raises(Exception):
            kg.connector.set_graph_uri(bad)
    assert kg.connector.get_graph_uri() == NS + "workspace-a"


SECRET = "s3cr3t-pw"


@pytest.mark.parametrize(
    "iri",
    [
        f"https://user:{SECRET}@x@host/unit",
        f"https://user:{SECRET}@[not-ip]/unit",
        f"https://user:{SECRET}@host:8o/unit",
        f"https://user:{SECRET}@host/%zz",
        f"https://user:{SECRET}@host/a[1]",
    ],
)
def test_rejected_iri_is_not_repeated_in_errors_or_logs(kg, caplog, iri):
    caplog.set_level("DEBUG")
    calls = [
        lambda: sparql_iri(iri),
        lambda: kg.connector.get_unit_by_uri(iri),
        lambda: kg.connector.load_node_by_uri(iri),
        lambda: kg.connector.set_graph_uri(iri),
    ]
    for call in calls:
        with pytest.raises(Exception) as error:
            call()
        assert SECRET not in str(error.value)
    assert SECRET not in caplog.text


def test_save_node_rejects_unsafe_subject(kg):
    # rdflib already refuses to serialize IRIs with "<>" or spaces, not newlines
    asset = AbstractAsset(uri="http://x/a\nb", label="x")
    with pytest.raises(InvalidSparqlValue):
        kg.connector.save_node(asset)
    assert kg.service.queries == []


def test_save_rejects_unsafe_object_iri_before_any_query(kg):
    for bad in ["relative-property", "http://x/p%zz", "http://x/p\nq"]:
        asset = AbstractAsset(
            uri=NS + "a", label="a", assetProperties=[URIRefNode(uri=bad)]
        )
        with pytest.raises(InvalidSparqlValue):
            kg.connector.save_node(asset)
    assert kg.service.queries == []


def stored(service, node, predicate):
    # objects in any named graph
    node = node if isinstance(node, BNode) else URIRef(node)
    return [str(q[2]) for q in service.ds.quads((node, predicate, None, None))]


def test_text_that_looks_like_a_prologue_stays_data(kg):
    other = add_asset(kg.service, "other", graph=NS + "workspace-b")

    kg.connector.save_node(
        AbstractAsset(uri=NS + "doc", label="doc", assetDescription=PROLOGUE_TEXT)
    )
    assert stored(kg.service, NS + "doc", GRAPH_MODEL.assetDescription) == [
        PROLOGUE_TEXT
    ]

    changed = PROLOGUE_TEXT.replace("last", "final")
    kg.connector.update_node({"uri": NS + "doc", "assetDescription": changed})
    assert stored(kg.service, NS + "doc", GRAPH_MODEL.assetDescription) == [changed]
    assert stored(kg.service, other, RDFS.label) == ["other"]


def test_models_without_uri_are_saved_as_blank_nodes(kg):
    asset = AbstractAsset(
        uri=NS + "named",
        label="named",
        assetProperties=[AbstractAssetProperty(label="anonymous child")],
    )

    assert kg.connector.save_node(asset)
    assert kg.connector.save_node(AbstractAsset(label="anonymous asset"))

    quads = list(kg.service.ds.quads((None, None, None, None)))
    (child,) = [q[2] for q in quads if q[1] == GRAPH_MODEL.assetProperties]
    assert stored(kg.service, child, RDFS.label) == ["anonymous child"]
    assert "anonymous asset" in {str(q[2]) for q in quads if q[1] == RDFS.label}


def test_clearing_an_anonymous_child_keeps_other_data(kg):
    asset = AbstractAsset(
        uri=NS + "parent",
        label="parent",
        assetDescription="kept",
        assetProperties=[AbstractAssetProperty(label="anonymous child")],
    )
    kg.connector.save_node(asset)

    kg.connector.update_node({"uri": NS + "parent", "assetProperties": None})

    assert stored(kg.service, NS + "parent", GRAPH_MODEL.assetProperties) == []
    assert stored(kg.service, NS + "parent", GRAPH_MODEL.assetDescription) == ["kept"]
    assert stored(kg.service, NS + "parent", RDFS.label) == ["parent"]


def test_update_does_not_recreate_a_node_deleted_meanwhile(kg):
    kg.connector.save_node(AbstractAsset(uri=NS + "gone", label="old"))
    real_update = kg.service.graph_update

    def delete_first(update):
        # another request deletes the node after update_node looked up its class
        kg.service.graph_update = real_update
        kg.connector.delete_node(NS + "gone")
        return real_update(update)

    kg.service.graph_update = delete_first
    kg.connector.update_node({"uri": NS + "gone", "label": "new"})

    assert list(kg.service.ds.quads((URIRef(NS + "gone"), None, None, None))) == []


def test_update_writes_new_values(kg):
    kg.connector.save_node(AbstractAsset(uri=NS + "kept", label="old"))

    kg.connector.update_node({"uri": NS + "kept", "label": "new"})

    assert stored(kg.service, NS + "kept", RDFS.label) == ["new"]
    assert stored(kg.service, NS + "kept", RDF.type) == [str(GRAPH_MODEL.AbstractAsset)]


def test_pages_with_anonymous_nodes_still_load(kg):
    kg.connector.save_node(AbstractAsset(uri=NS + "named", label="named"))
    kg.connector.save_node(AbstractAsset(label="anonymous asset"))

    # (load_all_nodes uses the same filter; rdflib cannot run its
    # zero-length property path over a VALUES variable, GraphDB can)
    by_class = kg.connector.load_nodes_by_class(str(GRAPH_MODEL.AbstractAsset))
    by_label = kg.connector.find_node_by_attribute(
        None, "label", "a", operator="contains"
    )

    for found in [by_class, by_label]:
        assert [str(node.uri) for node in found] == [NS + "named"]


# --- connector: literals are escaped and still match ---------------------------


def test_unit_search_escapes_the_search_term(kg):
    add_unit(kg.service, "quote", 'inch "tricky" \\ unit')
    add_unit(kg.service, "metre", "metre")

    assert kg.connector.search_unit('"tricky" \\') == [
        {"uri": str(UNIT.quote), "symbol": "quote", "prefName": 'inch "tricky" \\ unit'}
    ]
    # an injection attempt is only text that matches nothing
    assert kg.connector.search_unit('")) } UNION { ?unit ?p ?literal #') == []


def test_unit_search_ignores_case_of_the_search_term(kg):
    add_unit(kg.service, "degreeCelsius", "degree celsius")

    found = kg.connector.search_unit("Celsius")

    assert [unit["uri"] for unit in found] == [str(UNIT.degreeCelsius)]


def test_unit_by_uri_still_finds_the_unit(kg):
    unit = add_unit(kg.service, "metre", "metre")
    assert kg.connector.get_unit_by_uri(str(unit))[0]["uri"] == str(unit)


def test_label_with_quotes_and_backslashes_is_found(kg):
    # rdflib, unlike GraphDB, does not treat "x"^^xsd:string (what save_node
    # writes) as equal to "x", so the label is added as a plain literal here.
    add_asset(kg.service, "tricky", label=TRICKY)
    add_asset(kg.service, "plain")

    found = kg.connector.find_node_by_attribute(None, "label", TRICKY)

    assert [str(node.uri) for node in found] == [NS + "tricky"]
    assert str(found[0].label) == TRICKY


def test_saved_label_is_found_with_a_typed_value(kg):
    kg.connector.save_node(AbstractAsset(uri=NS + "tricky", label=TRICKY))

    found = kg.connector.find_node_by_attribute(
        None, "label", TRICKY_SPARQL + "^^xsd:string"
    )

    assert [str(node.uri) for node in found] == [NS + "tricky"]


def test_unicode_escaped_tagged_value_matches(kg):
    node = URIRef(add_asset(kg.service, "tagged"))
    kg.service.ds.graph(URIRef(NS + "workspace-a")).add(
        (node, GRAPH_MODEL.assetType, Literal("A", lang="en"))
    )

    found = kg.connector.find_node_by_attribute(None, "assetType", '"\\u0041"@en')

    assert [str(n.uri) for n in found] == [str(node)]


def test_attribute_value_cannot_add_graph_patterns(kg):
    add_asset(kg.service, "mine")
    add_asset(kg.service, "theirs", graph=NS + "workspace-b")

    injected = '"x" . } GRAPH ?g { ?node ?p ?o'
    assert kg.connector.find_node_by_attribute(None, None, injected) == []
    assert kg.connector.find_node_by_attribute(None, None, injected, operator="ne")
    found = kg.connector.find_node_by_attribute(None, None, injected, operator="ne")
    assert NS + "theirs" not in {str(node.uri) for node in found}


# --- connector: advanced search operators -------------------------------------


def test_advanced_search_compares_with_operators(kg):
    add_asset(kg.service, "small", assetDescription=Literal(5))
    add_asset(kg.service, "large", assetDescription=Literal(12))
    add_asset(kg.service, "text", assetType=Literal("Temperature sensor"))

    def search(value, operator, attribute="assetDescription"):
        found = kg.connector.find_node_by_attribute(
            None, attribute, value, operator=operator
        )
        return sorted(str(node.uri).removeprefix(NS) for node in found)

    assert search("10", "gt") == ["large"]
    assert search("5", "le") == ["small"]
    assert search("12", "eq") == ["large"]
    assert search("Temp", "contains", "assetType") == ["text"]
    assert search("temp", "contains", "assetType") == []
    assert search("Temp", "starts_with", "assetType") == ["text"]
    assert search("sensor", "ends_with", "assetType") == ["text"]
    assert search("sensor", "ne", "assetType") == ["text"]
    assert search("12", None) == ["large"]


def test_text_operators_search_for_the_text_as_given(kg):
    add_asset(kg.service, "twowords", label="two words")
    add_asset(kg.service, "oneword")

    found = kg.connector.find_node_by_attribute(None, "label", " ", operator="contains")

    assert [str(node.label) for node in found] == ["two words"]


def test_uri_values_are_checked_as_given(kg):
    for operator in [None, "eq", "contains"]:
        with pytest.raises(InvalidSparqlValue):
            kg.connector.find_node_by_attribute(
                None, None, " http://x/a", is_value_uri=True, operator=operator
            )
        with pytest.raises(InvalidSparqlValue):
            kg.connector.find_node_by_attribute(
                None, None, "relative", is_value_uri=True, operator=operator
            )
    assert kg.service.queries == []


def test_advanced_search_by_type_still_works(kg):
    add_asset(kg.service, "a1")

    found = kg.connector.find_node_by_attribute(
        str(GRAPH_MODEL.AbstractAsset), "label", "a1"
    )

    assert [str(node.uri) for node in found] == [NS + "a1"]


def test_advanced_search_rejects_unknown_operator_and_raw_condition(kg):
    for bad in ["?value > 10", "CONTAINS(STR(?value), 'x')", "like"]:
        with pytest.raises(InvalidSparqlValue):
            kg.connector.find_node_by_attribute(None, None, "10", operator=bad)
    with pytest.raises(TypeError):
        kg.connector.find_node_by_attribute(
            None, None, "10", filtering_condition="?value > 10"
        )
    assert kg.service.queries == []


# --- route parameters ----------------------------------------------------------
# kg_endpoints cannot be imported without GraphDB (BE-76), so the dependency is
# mounted on a route with the same parameters.


@pytest.fixture
def search_app():
    from fastapi import Depends, FastAPI, Query
    from fastapi.testclient import TestClient

    from sindit.api.advanced_search_params import (
        FILTERING_CONDITION_GONE,
        reject_filtering_condition,
    )

    app = FastAPI()

    @app.get("/kg/advanced_search_node")
    def advanced_search_node(
        attribute_value: str = Query(...),
        operator: SearchOperator = None,
        _no_filtering_condition: None = Depends(reject_filtering_condition),
    ):
        return [attribute_value, operator]

    return SimpleNamespace(client=TestClient(app), message=FILTERING_CONDITION_GONE)


def test_legacy_check_runs_on_the_event_loop():
    import inspect

    from sindit.api.advanced_search_params import reject_filtering_condition

    # a sync dependency would run in a worker thread after authentication
    # has set the workspace graph (shared-graph race, BE-01)
    assert inspect.iscoroutinefunction(reject_filtering_condition)


def test_route_schema_requires_value_and_deprecates_condition(search_app):
    schema = search_app.client.get("/openapi.json").json()
    params = {
        p["name"]: p
        for p in schema["paths"]["/kg/advanced_search_node"]["get"]["parameters"]
    }
    assert params["attribute_value"]["required"] is True
    assert params["filtering_condition"]["deprecated"] is True


def test_route_answers_legacy_condition_with_migration_message(search_app):
    for query in [
        "filtering_condition=?value > 10",
        "filtering_condition=x&attribute_value=1",
    ]:
        response = search_app.client.get(f"/kg/advanced_search_node?{query}")
        assert response.status_code == 422
        assert response.json()["detail"] == search_app.message

    assert search_app.client.get("/kg/advanced_search_node").status_code == 422
    assert search_app.client.get(
        "/kg/advanced_search_node?attribute_value=10&operator=gt"
    ).json() == ["10", "gt"]
    bad = search_app.client.get("/kg/advanced_search_node?attribute_value=1&operator=>")
    assert bad.status_code == 422
