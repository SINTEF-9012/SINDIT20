import json
import os
from collections import deque
from io import StringIO
from typing import NamedTuple
from uuid import uuid4

import pandas as pd
from sindit.common.semantic_knowledge_graph.GraphDBPersistenceService import (
    GraphDBQueryError,
)
from sindit.common.semantic_knowledge_graph.rdf_model import (
    MapTo,
    RDFModel,
    UnknownNodeClass,
    most_specific_mapped_class,
)
from sindit.common.semantic_knowledge_graph.SemanticKGPersistenceService import (
    SemanticKGPersistenceService,
)
from sindit.knowledge_graph.graph_model import (
    GRAPH_MODEL,
    KG_NS,
    AbstractAsset,
    AbstractAssetProperty,
    Connection,
    NodeURIClassMapping,
    PropertyCollection,
)
from sindit.knowledge_graph.relationship_model import RelationshipURIClassMapping
from sindit.knowledge_graph.dataspace_model import DataspaceURIClassMapping
from sindit.util.runtime_registry import workspace_generation
from sindit.knowledge_graph.sparql_values import (
    TEXT_OPERATORS,
    InvalidSparqlValue,
    fill_template,
    search_operator,
    sparql_filter,
    sparql_int,
    sparql_iri,
    sparql_literal,
    sparql_term,
    sparql_triples,
    sparql_value,
)
from pydantic import ValidationError
from rdflib import RDF, XSD, BNode, Graph, Literal, URIRef

# from initialize_connectors import update_connection_node, update_propery_node

# The query templates ship in the package: found from the package folder, not
# the working directory, so the backend starts from any directory.
QUERY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "queries")


def _query_path(name: str) -> str:
    return os.path.join(QUERY_DIR, name)


load_node_query_file = _query_path("load_node.sparql")
load_nodes_query_file = _query_path("load_nodes.sparql")
delete_node_query_file = _query_path("delete_node.sparql")
drop_graph_query_file = _query_path("drop_graph.sparql")
insert_data_query_file = _query_path("insert_data.sparql")
insert_delete_query_file = _query_path("insert_delete.sparql")
insert_delete_data_query_file = _query_path("insert_delete_data.sparql")
delete_node_values_query_file = _query_path("delete_node_values.sparql")
delete_relationship_query_file = _query_path("delete_relationship.sparql")
update_if_matches_query_file = _query_path("update_if_matches.sparql")
change_node_values_query_file = _query_path("change_node_values.sparql")
set_connection_status_query_file = _query_path("set_connection_status.sparql")
get_uris_by_class_uri_query_file = _query_path("get_uris_by_class_uri.sparql")
get_uris_by_classes_query_file = _query_path("get_uris_by_classes.sparql")
get_uris_by_classes_after_query_file = _query_path("get_uris_by_classes_after.sparql")
get_uris_by_class_uri_after_query_file = _query_path(
    "get_uris_by_class_uri_after.sparql"
)
get_class_uri_by_uri_query_file = _query_path("get_class_uri_by_uri.sparql")
node_has_triples_query_file = _query_path("node_has_triples.sparql")
get_referrers_query_file = _query_path("get_referrers.sparql")
get_members_query_file = _query_path("get_members.sparql")
get_inline_links_query_file = _query_path("get_inline_links.sparql")
mark_inline_members_query_file = _query_path("mark_inline_members.sparql")
prune_inline_marks_query_file = _query_path("prune_inline_marks.sparql")
delete_marked_inline_query_file = _query_path("delete_marked_inline.sparql")
get_input_mappings_query_file = _query_path("get_input_mappings.sparql")
list_named_graphs_query_file = _query_path("list_named_graphs.sparql")
search_unit_query_file = _query_path("find_unit.sparql")
get_all_units_query_file = _query_path("get_all_units.sparql")
search_unit_by_uri_query_file = _query_path("find_unit_by_uri.sparql")
get_all_relationship_types_query_file = _query_path("get_all_relationship_types.sparql")

get_relationships_by_node_query_file = _query_path("get_relationships_by_node.sparql")

get_node_types_query_file = _query_path("get_node_types.sparql")

advanced_search_query_file = _query_path("advanced_search_node.sparql")

SAMM_EXTENDS = "urn:samm:org.eclipse.esmf.samm:meta-model:2.1.0#extends"


def _read_query(query_file: str) -> str:
    with open(query_file, "r") as f:
        return f.read()


def _class_values(uri_class_mapping: dict) -> str:
    """The classes of ``uri_class_mapping`` for a ``VALUES`` list.
    The list queries keep only nodes of these classes before OFFSET/LIMIT,
    because nodes of other classes cannot be loaded and would leave a short
    page while more nodes follow (BE-60)."""
    return " ".join(sparql_iri(str(uri)) for uri in uri_class_mapping)


def _mapped_uris(mapping) -> set[str]:
    """The property URIs an AI inference property's ``inputMapping`` (a JSON
    object of feature names to URIs) names; none if it is not one."""
    try:
        parsed = json.loads(str(mapping))
    except ValueError:
        return set()
    if not isinstance(parsed, dict):
        return set()
    return {v.strip() for v in parsed.values() if isinstance(v, str)}


def _blank(term: str) -> bool:
    """A blank node as SPARQL CSV results write it (``_:label``); an IRI
    always starts with its scheme."""
    return term.startswith("_:")


_RELATIONSHIP_ENDS = {
    str(GRAPH_MODEL.relationshipSource),
    str(GRAPH_MODEL.relationshipTarget),
}


def _own_list(node):
    """The predicate an asset or a property collection lists its own nodes
    with; None for another node."""
    if isinstance(node, AbstractAsset):
        return GRAPH_MODEL.assetProperties
    if isinstance(node, PropertyCollection):
        return GRAPH_MODEL.collectionProperties
    return None


def _owner_lists(nodes) -> list[tuple[str, str]]:
    """(URI, predicate) of each of ``nodes`` that lists its own nodes."""
    return [
        (str(node.uri), str(predicate))
        for node in nodes
        if (predicate := _own_list(node)) is not None
    ]


class OwnedNodes(NamedTuple):
    """What a delete of an asset or a collection takes with it
    (:meth:`SINDITKGConnector.properties_owned_by`): ``properties`` in
    cleanup order; ``owner_lists`` of the named nodes deleted; how often the
    update marks (``reach_runs``) and unmarks (``prune_runs``) inline
    nodes."""

    properties: list
    owner_lists: list
    reach_runs: int
    prune_runs: int


class InlineLinks:
    """The links around the blank (inline) nodes of a workspace graph, read
    in one result (``get_inline_links.sparql``), so their labels hold. Used to
    find what a delete of named nodes takes with it (BE-72)."""

    def __init__(self, rows):
        self.into: dict[str, set[str]] = {}  # blank node -> what refers to it
        self.out: dict[tuple[str, str], list[str]] = {}  # (subject, predicate)
        self.ends: dict[str, set[str]] = {}  # relationship -> its ends
        self.blank_referrers: dict[str, set[str]] = {}  # named node -> blanks
        for s, p, o, kind in rows:
            if kind == "mapping":  # the JSON text of an inline AI property
                for uri in _mapped_uris(o):
                    self.blank_referrers.setdefault(uri, set()).add(s)
                continue
            self.out.setdefault((s, p), []).append(o)  # the rows are distinct
            if p in _RELATIONSHIP_ENDS:
                self.ends.setdefault(s, set()).add(o)
            if _blank(o):
                self.into.setdefault(o, set()).add(s)
            elif _blank(s) and p != str(GRAPH_MODEL.dataspaceAssets):
                self.blank_referrers.setdefault(o, set()).add(s)

    def collection(self, blank: str) -> bool:
        """Whether the blank node is a property collection."""
        return str(GRAPH_MODEL.PropertyCollection) in self.out.get(
            (blank, str(RDF.type)), []
        )

    def members(self, owner: str, predicate) -> list[str]:
        """What ``owner`` lists through ``predicate`` (named and blank)."""
        return self.out.get((owner, str(predicate)), [])

    def blank_members(self, blank: str) -> list[str]:
        """What an inline property collection lists; nothing for another
        blank node."""
        if not self.collection(blank):
            return []
        return self.members(blank, GRAPH_MODEL.collectionProperties)

    def gone(self, deleted: set[str], inline: set[str]):
        """A test whether a referrer goes with the ``deleted`` named nodes
        and the ``inline`` blank nodes: it is one of them, or a relationship
        with another end among the named ones."""

        def test(referrer: str, referred: str = None) -> bool:
            """``referred``: the node it refers to, no end that counts."""
            ends = self.ends.get(referrer, set()) - {referred}
            return referrer in deleted or referrer in inline or bool(ends & deleted)

        return test

    def deleted_with(self, owner_lists, deleted: set[str]):
        """The inline property collections (blank nodes) a delete of the named
        nodes ``deleted`` takes with it, and the number of runs of
        ``mark_inline_members.sparql`` and of ``prune_inline_marks.sparql``
        that find them, as the update does.

        Candidates are the inline collections ``owner_lists`` (pairs of a
        deleted node and the predicate it lists its own nodes with) list,
        and those the candidates list, at any depth. A candidate
        stays if anything else refers to it (any predicate): a node that
        stays, or another candidate that stays. Cycles among candidates go
        together."""
        marked: set[str] = set()
        level = {
            o
            for owner, predicate in owner_lists
            for o in self.members(owner, predicate)
            if _blank(o) and self.collection(o)
        }
        reach_runs = 0
        while level:
            reach_runs += 1
            marked |= level
            level = {
                o
                for b in level
                for o in self.blank_members(b)
                if _blank(o) and self.collection(o)
            } - marked
        prune_runs = 0
        while True:
            gone = self.gone(deleted, marked)
            staying = {
                b
                for b in marked
                if not all(gone(referrer) for referrer in self.into.get(b, ()))
            }
            if not staying:
                return marked, reach_runs, prune_runs
            marked -= staying
            prune_runs += 1


class NodeNotFound(ValueError):
    """The node to load is not stored in the workspace graph. A
    ``ValueError`` with the loader's earlier message, so callers that catch
    that keep working; ``load_node_by_uri`` raised a plain ``ValueError``
    for this before, as it still does for a node whose class is unknown."""


class InvalidNode(ValueError):
    """The values sent for a node are not valid for its class (or the node
    cannot be updated through the API). ``errors``: what the client can be
    told, without the values themselves (BE-32)."""

    def __init__(self, message: str, errors=None):
        super().__init__(message)
        self.errors = errors if errors is not None else message


class NodeExists(Exception):
    """A create-only save (``save_node(..., overwrite=False)``) found stored
    data under URIs it would replace (X-01, decision 3); nothing was
    written. ``uris``: those URIs. ``replaceable``: false when one of them
    is stored as a node of another class, which a save with overwrite
    refuses too."""

    def __init__(self, uris, replaceable: bool = True):
        self.uris = sorted(uris)
        self.replaceable = replaceable
        super().__init__("A node with this URI already exists: " + ", ".join(self.uris))


class NoWorkspaceGraph(RuntimeError):
    """A workspace query was sent through the root KG connector, which has no
    workspace graph (BE-01, decision 26). The caller must use the connector
    bound to its workspace (``SINDITKGConnector.for_graph``)."""


class SINDITKGConnector:
    """Reads and writes one workspace graph of the knowledge graph.

    The shared instance (``initialize_kg_connectors.sindit_kg_connector``) is
    the root: it has no workspace graph. It makes bound connectors
    (:meth:`for_graph`) and runs the queries that do not depend on a
    workspace (units, node and relationship types, the named-graph list); a
    workspace query on it raises :class:`NoWorkspaceGraph`. An instance from
    :meth:`for_graph` is bound to one graph for its whole life: pass it to
    the code that works on that workspace."""

    def __init__(self, kg_service: SemanticKGPersistenceService):
        self.__kg_service = kg_service
        # None for the root; set once by ``for_graph``.
        self.__graph_uri = None

    def is_ready(self) -> bool:
        """Whether the knowledge graph answers a trivial query now (the
        readiness check, BE-77)."""
        return bool(self.__kg_service.is_ready())

    def _graph(self) -> URIRef:
        if self.__graph_uri is None:
            raise NoWorkspaceGraph(
                "The root KG connector has no workspace graph; use the "
                "connector bound to the workspace (for_graph())."
            )
        return self.__graph_uri

    def get_graph_uri(self):
        return str(self._graph())

    def _graph_iri(self) -> str:
        return sparql_iri(str(self._graph()))

    def _query(self, query_file: str, **terms) -> str:
        """Read a query template and fill in ``terms`` (already-safe SPARQL
        terms) and, if the template has one, the workspace graph, in one
        pass."""
        template = _read_query(query_file)
        if "[graph_uri]" in template:
            terms["graph_uri"] = self._graph_iri()
        return fill_template(template, **terms)

    def set_graph_uri(self, uri: str):
        """Refused: no connector changes its graph (BE-01). The root has
        none, and a worker holding a bound connector must keep writing to the
        workspace it was created for."""
        if self.__graph_uri is not None:
            raise RuntimeError(
                "This KG connector is bound to one workspace graph; use "
                "for_graph() for another graph."
            )
        raise RuntimeError(
            "The root KG connector has no workspace graph; use for_graph() "
            "for a workspace."
        )

    @staticmethod
    def _workspace_graph(uri: str) -> URIRef:
        try:
            # check if uri is valid, otherwise concat it with the default graph uri
            if not uri.startswith("http"):
                uri = str(KG_NS) + uri
            sparql_iri(uri)
            return URIRef(uri)
        except Exception as e:
            raise Exception(f"Failed to set the graph uri. Reason: {e}")

    def for_graph(self, graph_uri: str) -> "SINDITKGConnector":
        """Return a connector on the same KG service that reads and writes
        ``graph_uri`` only, for its whole life (``set_graph_uri`` refuses to
        change it), so a request or a background worker uses its own
        workspace whatever other connectors do."""
        scoped = SINDITKGConnector(self.__kg_service)
        scoped.__graph_uri = self._workspace_graph(graph_uri)
        # Which workspace with this graph it belongs to (B10.1).
        scoped.workspace_generation = workspace_generation(str(scoped.__graph_uri))
        return scoped

    def get_graph_uris(self):
        with open(list_named_graphs_query_file, "r") as f:
            try:
                query = f.read()
                query_result = self.__kg_service.graph_query(query, "text/csv")
                df = pd.read_csv(StringIO(query_result), sep=",")
                return df["g"].to_list()
            except Exception as e:
                raise Exception(f"Failed to get the graph uris. Reason: {e}")

    def _unit_rows(self, query: str) -> list:
        query_result = self.__kg_service.graph_query(query, "text/csv")
        df = pd.read_csv(StringIO(query_result), sep=",")

        if not df.empty:
            # rename the columns unit to uri
            df.rename(columns={"unit": "uri"}, inplace=True)
            # convert the dataframe to a list of dictionaries, ignore nan values
            # replace nan with None
            return df.apply(lambda x: x.dropna().to_dict(), axis=1).tolist()

        return []

    def search_unit(self, search_term: str):
        """Units whose labels contain ``search_term``, ignoring case."""
        query = self._query(
            search_unit_query_file, search_term=sparql_literal(search_term)
        )
        try:
            return self._unit_rows(query)
        except Exception as e:
            raise Exception(f"Failed to search for the unit. Reason: {e}")

    def get_unit_by_uri(self, uri: str):
        query = self._query(search_unit_by_uri_query_file, unit_uri=sparql_iri(uri))
        try:
            return self._unit_rows(query)
        except Exception as e:
            raise Exception(f"Failed to search for the unit. Reason: {e}")

    def get_all_units(self):
        with open(get_all_units_query_file, "r") as f:
            try:
                query = f.read()
                query_result = self.__kg_service.graph_query(query, "text/csv")
                df = pd.read_csv(StringIO(query_result), sep=",")

                if not df.empty:
                    # rename the columns unit to uri
                    df.rename(columns={"unit": "uri"}, inplace=True)
                    # convert the dataframe to a list of dictionaries, ignore nan values
                    # replace nan with None
                    df_dict = df.apply(lambda x: x.dropna().to_dict(), axis=1).tolist()

                    return df_dict

                return []

            except Exception as e:
                raise Exception(f"Failed to get all units. Reason {e}")

    def get_all_data_types(self):
        list_data_types = []
        list_data_types.append({"uri": XSD.string, "label": "string"})
        list_data_types.append({"uri": XSD.integer, "label": "integer"})
        list_data_types.append({"uri": XSD.float, "label": "float"})
        list_data_types.append({"uri": XSD.boolean, "label": "boolean"})
        list_data_types.append(
            {"uri": XSD.dateTimeStamp, "label": "dateTime | dateTimeStamp"}
        )
        return list_data_types

    def load_node_by_uri(
        self,
        node_uri: str,
        node_class=None,
        depth: int = 1,
    ) -> RDFModel:
        ret = self._load_node_optimized(node_uri, node_class, depth)
        node = ret[node_uri]

        # print(f"node uri: {node_uri}, depth: {depth}")
        # print(node)
        return node

    def _load_node_optimized(
        self,
        node_uri: str,
        node_class=None,
        depth: int = 1,
        created_individuals: dict = {},
        uri_class_mapping: dict = NodeURIClassMapping,
    ) -> RDFModel:
        """Optimized version that fetches up to `depth` levels in a single
        query using nested OPTIONAL blocks."""
        if depth < 1:
            depth = 1

        # Build CONSTRUCT triples
        construct_triples = ["?s0 ?p0 ?o0 ."]
        for level in range(1, depth):
            construct_triples.append(f"?o{level - 1} ?p{level} ?o{level} .")

        # Build WHERE with properly nested OPTIONALs
        where_lines = [
            f"BIND({sparql_iri(str(node_uri))} AS ?s0) .",
            "?s0 ?p0 ?o0 .",
        ]
        open_blocks = 0
        for level in range(1, depth):
            where_lines.append("OPTIONAL {")
            where_lines.append(f"  ?o{level - 1} ?p{level} ?o{level} .")
            open_blocks += 1
        # Close OPTIONAL blocks
        where_lines.extend("}" for _ in range(open_blocks))

        query = f"""
        CONSTRUCT {{
            {' '.join(construct_triples)}
        }}
        WHERE {{
            GRAPH {self._graph_iri()} {{
                {' '.join(where_lines)}
            }}
        }}
        """

        # Execute single query to get all data
        query_result = self.__kg_service.graph_query(query, "application/x-trig")
        full_graph = Graph()
        full_graph.parse(data=query_result, format="trig")
        if node_class is None and (URIRef(node_uri), None, None) not in full_graph:
            raise NodeNotFound(
                "Cannot determine node_class from class_uri "
                "or node_uri. "
                "Either the class_uri is not defined in the model "
                "or the node does not exist "
                "in the knowledge graph"
            )

        # Deserialize the complete graph
        ret = RDFModel.deserialize(
            full_graph,
            node_class,
            URIRef(node_uri),
            created_individuals=created_individuals,
            uri_class_mapping=uri_class_mapping,
        )
        return ret

    def _load_node(
        self,
        node_uri: str,
        node_class=None,
        depth: int = 1,
        created_individuals: dict = {},
        uri_class_mapping: dict = NodeURIClassMapping,
    ) -> RDFModel:
        query_template = _read_query(load_node_query_file)
        graph_iri = self._graph_iri()

        loop = depth
        full_graph = Graph()

        nodes = [URIRef(node_uri)]
        visited = set()
        while loop > 0:
            loop -= 1
            children = []
            while len(nodes) > 0:
                current_node_uri = nodes.pop()
                if current_node_uri in visited:
                    continue
                visited.add(current_node_uri)
                query = fill_template(
                    query_template,
                    graph_uri=graph_iri,
                    node_uri=sparql_iri(str(current_node_uri)),
                )
                query_result = self.__kg_service.graph_query(
                    query, "application/x-trig"
                )
                g = Graph()
                g.parse(data=query_result, format="trig")
                if len(g) > 0 and loop > 0:
                    for _, _, o in g.triples((current_node_uri, None, None)):
                        if isinstance(o, URIRef):
                            children.append(o)

                full_graph += g

            nodes = children
            if len(nodes) == 0:
                break

        # print(f"Lenght of g: {len(full_graph)}")

        ret = RDFModel.deserialize(
            full_graph,
            node_class,
            URIRef(node_uri),
            created_individuals=created_individuals,
            uri_class_mapping=uri_class_mapping,
        )

        return ret

    def _load_nodes_optimized(
        self,
        node_uris: list[str],
        node_class=None,
        depth: int = 1,
        created_individuals: dict = {},
        uri_class_mapping: dict = NodeURIClassMapping,
    ) -> list[RDFModel]:
        """
        Load multiple root nodes with up to `depth` hops in a single SPARQL query.

        Args:
            node_uris: List of root node URIs (strings).
            node_class: Unused here (kept for parity).
            depth: Number of hops to traverse (>=1).
            uri_class_mapping: Mapping from class URI -> Python class.

        Returns:
            List of RDFModel instances for the
            provided roots (order preserved, uniques).
        """
        if not node_uris:
            return []

        if depth < 1:
            depth = 1

        # Normalize and deduplicate while preserving order
        seen = set()
        roots: list[str] = []
        for u in node_uris:
            su = str(u)
            if su not in seen:
                seen.add(su)
                roots.append(su)

        values_str = " ".join(sparql_iri(u) for u in roots)

        # CONSTRUCT triples
        construct_triples = ["?r ?p0 ?o0 ."]
        for level in range(1, depth):
            construct_triples.append(f"?o{level - 1} ?p{level} ?o{level} .")

        # WHERE with properly nested OPTIONALs
        where_lines = [
            f"VALUES ?r {{ {values_str} }}",
            "?r ?p0 ?o0 .",
        ]
        open_blocks = 0
        for level in range(1, depth):
            where_lines.append("OPTIONAL {")
            where_lines.append(f"  ?o{level - 1} ?p{level} ?o{level} .")
            open_blocks += 1
        where_lines.extend("}" for _ in range(open_blocks))

        query = f"""
        CONSTRUCT {{
            {' '.join(construct_triples)}
        }}
        WHERE {{
            GRAPH {self._graph_iri()} {{
                {' '.join(where_lines)}
            }}
        }}
        """

        # Execute single query
        query_result = self.__kg_service.graph_query(query, "application/x-trig")
        full_graph = Graph()
        full_graph.parse(data=query_result, format="trig")

        # Deserialize the whole subgraph once
        ret_map = RDFModel.deserialize_graph(
            full_graph,
            created_individuals=created_individuals,
            uri_class_mapping=uri_class_mapping,
        )

        # Return models for requested roots, preserving order and skipping missing
        models: list[RDFModel] = []
        for u in roots:
            m = ret_map.get(u)
            if m is not None:
                models.append(m)
        return models

    def load_nodes_by_class(
        self,
        class_uri: str,
        depth: int = 1,
        uri_class_mapping: dict = NodeURIClassMapping,
        skip: int = 0,
        limit: int = 10,
    ) -> list:
        query = self._query(
            get_uris_by_class_uri_query_file,
            class_uri=sparql_iri(str(class_uri)),
            class_uris=_class_values(uri_class_mapping),
            offset=sparql_int(skip),
            limit=sparql_int(limit),
        )
        query_result = self.__kg_service.graph_query(query, "text/csv")
        df = pd.read_csv(StringIO(query_result), sep=",")
        created_individuals = {}
        nodes = []
        """ for uri in df["node"]:
            ret = self._load_node(
                uri,
                None,
                depth,
                created_individuals=created_individuals,
                uri_class_mapping=uri_class_mapping,
            )
            created_individuals.update(ret)
            node = ret[uri]
            nodes.append(node) """
        # check if df is empty
        if df.empty:
            return []

        node_uris = df["node"].tolist()
        nodes = self._load_nodes_optimized(
            node_uris,
            None,
            depth,
            created_individuals=created_individuals,
            uri_class_mapping=uri_class_mapping,
        )

        return nodes

    def load_nodes_by_class_after(
        self,
        class_uri: str,
        after: str = "",
        limit: int = 10,
        depth: int = 1,
        uri_class_mapping: dict = NodeURIClassMapping,
    ) -> tuple[list, list[str]]:
        """One page of the nodes of ``class_uri`` (or a class extending it)
        whose URIs come after ``after`` in string order, and the page's URIs
        (in that order; the next page starts after the last one, and a page
        of fewer than ``limit`` URIs is the last). Unlike ``skip``, a node
        deleted meanwhile does not move a later one past the next page. An
        answer that is not a node list raises ``ValueError``."""
        query = self._query(
            get_uris_by_class_uri_after_query_file,
            class_uri=sparql_iri(str(class_uri)),
            class_uris=_class_values(uri_class_mapping),
            after=sparql_literal(after),
            limit=sparql_int(limit),
        )
        query_result = self.__kg_service.graph_query(query, "text/csv")
        df = pd.read_csv(StringIO(query_result), sep=",")
        if "node" not in df.columns:
            raise ValueError("The knowledge graph did not answer with a node list")
        if df.empty:
            return [], []
        node_uris = [str(uri) for uri in df["node"].tolist()]
        nodes = self._load_nodes_optimized(
            node_uris,
            None,
            depth,
            created_individuals={},
            uri_class_mapping=uri_class_mapping,
        )
        return nodes, node_uris

    def find_node_by_attribute(
        self,
        type_uri: str,
        attribute_uri: str,
        attribute_value: str,
        is_value_uri: bool = False,
        operator=None,
        uri_class_mapping: dict = NodeURIClassMapping,
        depth: int = 1,
        skip: int = 0,
        limit: int = 10,
    ) -> list:
        """Nodes (optionally of ``type_uri`` or a subtype) with an attribute
        whose value matches ``attribute_value``.

        ``attribute_uri`` is ``label`` (rdfs:label), a property name of the
        SINDIT model, or None for any attribute. Without ``operator`` the value
        must be equal (same term); with an operator (a :class:`SearchOperator`)
        the value is compared with it, see :func:`sparql_filter`.
        """
        if attribute_value is None:
            raise InvalidSparqlValue("attribute_value is required")
        # Surrounding spaces are dropped for literal values compared as terms
        # (as before); IRIs are checked as given and text operators search
        # for exactly the given text.
        text_operator = (
            operator is not None and search_operator(operator) in TEXT_OPERATORS
        )
        if not is_value_uri and not text_operator:
            attribute_value = attribute_value.strip()

        if type_uri is not None:
            filter_by_type = "?node rdf:type ?nodeType ."
            type_hierarchy_filter = (
                f"?nodeType ({sparql_iri(SAMM_EXTENDS)})* {sparql_iri(type_uri)} ."
            )
        else:
            filter_by_type = ""
            type_hierarchy_filter = ""

        if attribute_uri is None:
            predicate = "?attribute"
        elif attribute_uri == "label":
            predicate = "rdfs:label"
        else:
            predicate = sparql_iri(f"{GRAPH_MODEL}{attribute_uri}")

        if operator is None:
            term = sparql_value(attribute_value, is_uri=is_value_uri)
            filter_by_attribute = f"?node {predicate} {term} ."
        else:
            condition = sparql_filter(
                "value", operator, attribute_value, is_value_uri=is_value_uri
            )
            filter_by_attribute = f"?node {predicate} ?value . {condition}"

        query = self._query(
            advanced_search_query_file,
            class_uris=_class_values(uri_class_mapping),
            FILTER_BY_TYPE=filter_by_type,
            TYPE_HIERARCHY_FILTER=type_hierarchy_filter,
            FILTER_BY_ATTRIBUTE=filter_by_attribute,
            offset=sparql_int(skip),
            limit=sparql_int(limit),
        )

        query_result = self.__kg_service.graph_query(query, "text/csv")
        df = pd.read_csv(StringIO(query_result), sep=",")
        created_individuals = {}
        nodes = []
        """ for uri in df["node"]:
            ret = self._load_node(
                uri,
                None,
                1,
                created_individuals=created_individuals,
                uri_class_mapping=uri_class_mapping,
            )
            created_individuals.update(ret)
            node = ret[uri]
            nodes.append(node) """
        # check if df is empty
        if df.empty:
            return []

        node_uris = df["node"].tolist()
        nodes = self._load_nodes_optimized(
            node_uris,
            None,
            depth=depth,
            created_individuals=created_individuals,
            uri_class_mapping=uri_class_mapping,
        )
        return nodes

    def list_node_uris(
        self,
        uri_class_mapping: dict = NodeURIClassMapping,
        skip: int = 0,
        limit: int = 10,
        strict: bool = False,
        after: str | None = None,
    ) -> list[str]:
        """URIs of the nodes of the classes in ``uri_class_mapping`` (only
        those, not of other classes extending them, BE-60), ordered, one
        page: OFFSET/LIMIT, or with ``after`` the first ``limit`` URIs after
        it in string order (``skip`` is then ignored). With ``strict``,
        an answer that is not a node list (such as an error page from
        GraphDB) raises ``ValueError`` instead of reading as no nodes."""
        class_uris = _class_values(uri_class_mapping)

        # Read and fill the multi-class query
        if after is None:
            query = self._query(
                get_uris_by_classes_query_file,
                class_uris=class_uris,
                offset=sparql_int(skip),
                limit=sparql_int(limit),
            )
        else:
            query = self._query(
                get_uris_by_classes_after_query_file,
                class_uris=class_uris,
                after=sparql_literal(after),
                limit=sparql_int(limit),
            )

        # Execute and read URIs
        query_result = self.__kg_service.graph_query(query, "text/csv")
        df = pd.read_csv(StringIO(query_result), sep=",")
        if strict and "node" not in df.columns:
            raise ValueError("The knowledge graph did not answer with a node list")

        if df.empty:
            return []
        return df["node"].tolist()

    def load_all_nodes(
        self,
        uri_class_mapping: dict = NodeURIClassMapping,
        depth: int = 1,
        skip: int = 0,
        limit: int = 10,
    ) -> list:
        """
        Page across nodes from all classes in
        uri_class_mapping using a single SELECT with OFFSET/LIMIT,
        then hydrate them in one batch with _load_nodes_optimized.
        """
        node_uris = self.list_node_uris(uri_class_mapping, skip=skip, limit=limit)
        if not node_uris:
            return []

        # Hydrate in a single roundtrip
        created_individuals = {}
        nodes = self._load_nodes_optimized(
            node_uris,
            None,
            depth=depth,
            created_individuals=created_individuals,
            uri_class_mapping=uri_class_mapping,
        )

        return nodes

    def _update(self, query: str) -> bool:
        """Run ``query``; True once applied. An update the service did not
        apply raises ``GraphDBQueryError`` (the service raises it itself, or
        returns a falsy result or one with ``ok`` false)."""
        result = self.__kg_service.graph_update(query)
        if not result or not getattr(result, "ok", True):
            raise GraphDBQueryError("The knowledge graph did not apply the update")
        return True

    def delete_node(self, node_uri: str) -> bool:
        """Delete a node from the knowledge graph."""
        query = self._query(delete_node_query_file, node_uri=sparql_iri(node_uri))
        # A failure raises, never adding GraphDB's bytes body to a text
        # (that raised TypeError before, BE-32).
        return self._update(query)

    def drop_workspace_graph(self) -> bool:
        """Remove this connector's workspace graph with everything in it, in
        one update (a workspace's delete, B10.1); a graph that is gone
        already is no error. A failure raises ``GraphDBQueryError``."""
        return self._update(self._query(drop_graph_query_file))

    def delete_with_owned(self, node: RDFModel, owned: "OwnedNodes") -> bool:
        """Delete ``node`` and what :meth:`properties_owned_by` found it
        owns, in one update request: the inline nodes are marked (with a mark
        of this delete only) while the named nodes that list them are still
        stored, the named nodes are deleted as by :meth:`delete_node`, then
        the marked inline nodes. The request is applied as a whole or not at
        all, and leaves no mark (BE-72)."""
        uris = [sparql_iri(str(p.uri)) for p in owned.properties]
        uris.append(sparql_iri(str(node.uri)))
        operations = []
        mark = sparql_literal(uuid4().hex)
        if owned.reach_runs:
            lists = " ".join(
                f"({sparql_iri(owner)} {sparql_iri(predicate)})"
                for owner, predicate in owned.owner_lists
            )
            marking = self._query(
                mark_inline_members_query_file, owner_lists=lists, mark=mark
            )
            pruning = self._query(
                prune_inline_marks_query_file, deleted=", ".join(uris), mark=mark
            )
            operations += [marking] * owned.reach_runs
            operations += [pruning] * owned.prune_runs
        operations += [self._query(delete_node_query_file, node_uri=u) for u in uris]
        if owned.reach_runs:
            operations.append(self._query(delete_marked_inline_query_file, mark=mark))
        return self._update(" ;\n".join(operations))

    def delete_relationship(self, uri: str, class_uris) -> bool:
        """Delete the relationship ``uri`` (its triples and the triples that
        refer to it), if it has one of ``class_uris``. Unlike ``delete_node``
        it leaves the other triples of nodes that refer to it (BE-34)."""
        query = self._query(
            delete_relationship_query_file,
            node_uri=sparql_iri(uri),
            class_uris=" ".join(sparql_iri(str(c)) for c in sorted(class_uris)),
        )
        return self._update(query)

    def referrers(self, uri) -> dict[str, set[str]]:
        """The named nodes of the workspace graph that refer to ``uri``,
        apart from itself and the dataspaces that publish it, each with its
        ends (source and target) if it is a relationship. Blank nodes that
        refer to it are in :meth:`inline_links`."""
        df = self._select(get_referrers_query_file, uri)
        found: dict[str, set[str]] = {}
        for referrer, end in zip(df["referrer"], df["end"]):
            ends = found.setdefault(referrer, set())
            if end:
                ends.add(end)
        return found

    def inline_links(self) -> InlineLinks:
        """The links around the blank (inline) nodes of the workspace graph,
        in one result."""
        query = self._query(get_inline_links_query_file)
        query_result = self.__kg_service.graph_query(query, "text/csv")
        df = pd.read_csv(
            StringIO(query_result), sep=",", dtype=str, keep_default_na=False
        )
        return InlineLinks(zip(df["s"], df["p"], df["o"], df["kind"]))

    def _select(self, query_file: str, uri, **terms) -> pd.DataFrame:
        query = self._query(query_file, node_uri=sparql_iri(str(uri)), **terms)
        query_result = self.__kg_service.graph_query(query, "text/csv")
        return pd.read_csv(
            StringIO(query_result), sep=",", dtype=str, keep_default_na=False
        )

    def members(self, node: RDFModel) -> list[str]:
        """The named nodes an asset (``assetProperties``) or a property
        collection (``collectionProperties``) lists; none for another node.
        Blank nodes and literals are left out."""
        predicate = _own_list(node)
        if predicate is None:
            return []
        df = self._select(
            get_members_query_file, node.uri, predicate=sparql_iri(predicate)
        )
        return list(dict.fromkeys(df["child"]))

    def input_mapping_users(self) -> dict[str, set[str]]:
        """For each property URI an AI inference property of the workspace
        reads (``inputMapping``), the URIs of those inference properties."""
        query = self._query(get_input_mappings_query_file)
        query_result = self.__kg_service.graph_query(query, "text/csv")
        df = pd.read_csv(
            StringIO(query_result), sep=",", dtype=str, keep_default_na=False
        )
        users: dict[str, set[str]] = {}
        for node, mapping in zip(df["node"], df["mapping"]):
            for uri in _mapped_uris(mapping):
                users.setdefault(uri, set()).add(node)
        return users

    def properties_owned_by(self, node: RDFModel) -> "OwnedNodes":
        """What a delete of ``node``, an asset or a property collection,
        takes with it (BE-72, decision 10): the named properties of a known
        class and the inline (blank-node) property collections its list
        reaches, through the lists of collections (named or inline) among
        them, that nothing else refers to (by a link, a relationship or an
        AI inference property's ``inputMapping``, named or inline). A node
        that goes with it does not count, nor does a relationship to one of
        them (deleting a node deletes its relationships), so nodes that only
        refer to each other go together. Only an asset's and a collection's
        lists are followed.

        The properties come in cleanup order, those found later first;
        :meth:`delete_with_owned` deletes them all in one update."""
        links = self.inline_links()
        root = str(node.uri)
        named: dict[str, RDFModel] = {}  # in the order found
        inline: set[str] = set()
        left_alone: set[str] = set()
        queue = deque([node])
        while queue:
            owner = queue.popleft()
            if isinstance(owner, str):  # an inline collection
                listed = links.blank_members(owner)
            else:
                predicate = _own_list(owner)
                if predicate is None:
                    continue
                listed = self.members(owner) + [
                    o for o in links.members(str(owner.uri), predicate) if _blank(o)
                ]
            for uri in listed:
                if uri == root or uri in named or uri in inline or uri in left_alone:
                    continue
                if _blank(uri):
                    if links.collection(uri):
                        inline.add(uri)
                        queue.append(uri)
                    continue
                try:
                    prop = self.load_node_by_uri(uri)
                except (NodeNotFound, UnknownNodeClass):
                    left_alone.add(uri)  # nothing, or nothing known
                    continue
                if not isinstance(prop, AbstractAssetProperty):
                    left_alone.add(uri)
                    continue
                named[uri] = prop
                queue.append(prop)

        # What refers to each candidate, with a relationship's ends.
        referrers: dict[str, dict[str, set[str]]] = {}
        mapping_users = self.input_mapping_users() if named else {}
        for uri in named:
            referrers[uri] = self.referrers(uri)
            for user in mapping_users.get(uri, set()) | links.blank_referrers.get(
                uri, set()
            ):
                if user != uri:
                    referrers[uri].setdefault(user, set())
        for blank in inline:
            referrers[blank] = {
                r: links.ends.get(r, set()) for r in links.into.get(blank, ())
            }

        # Drop the candidates something that stays refers to, until none is.
        while True:
            deleting = {root, *named}
            gone = links.gone(deleting, inline)
            staying = {
                candidate
                for candidate in (*named, *inline)
                if any(
                    not gone(referrer, candidate)
                    and not (ends - {candidate}) & deleting
                    for referrer, ends in referrers[candidate].items()
                )
            }
            if not staying:
                break
            named = {u: p for u, p in named.items() if u not in staying}
            inline -= staying

        lists = _owner_lists([node, *named.values()])
        found, reach_runs, prune_runs = links.deleted_with(lists, deleting)
        if found != inline:  # never: the update would delete other nodes
            raise RuntimeError("The inline collections of the delete disagree")
        return OwnedNodes(list(reversed(named.values())), lists, reach_runs, prune_runs)

    def update_node(
        self,
        node_dict: dict,  # to accept any types of node
        overwrite: bool = True,  # otherwise, keep both old and new data
        uri_class_mapping: dict = NodeURIClassMapping,
        changed_keys: set | None = None,
        clear_when_changed: dict | None = None,
    ) -> bool:
        """PATCH-style update of a node in the knowledge graph.

        Only the predicates corresponding to keys explicitly present in
        ``node_dict`` are touched. Predicates not in ``node_dict`` are left
        completely untouched.

        Semantics for each touched key:

        * value is ``None`` -> all triples ``(<uri>, predicate, *)`` are
          deleted from the graph (the predicate is cleared).
        * value is not ``None`` and ``overwrite=True`` -> all old triples for
          the predicate are deleted, then the new value is inserted.
        * value is not ``None`` and ``overwrite=False`` -> the new value is
          added to the stored ones (a value already stored stays once).

        The old values deleted are those stored when the update runs, not
        when the node was read. A nested node with a uri is a reference:
        only the link to it is written, not its own triples. If the node no
        longer has the class it is updated as (deleted, or replaced with
        another class), nothing is deleted or inserted. Of several stored
        classes, that is the one loading uses (``mapped_class_uri``: a
        mapped one, the most specific).

        If ``changed_keys`` is given, the keys whose stored values the
        update changed are added to it once it has succeeded (values that
        are nested nodes without a uri count as changed).

        ``clear_when_changed`` maps a node class to ``(triggers, cleared)``:
        for a node of that class (or a subclass), if a key of ``triggers``
        changes, the keys in ``cleared`` are left without a value: whatever
        is stored for them when the update runs is deleted in the same
        update, and values ``node_dict`` gives them are not inserted.
        """
        if "uri" not in node_dict:
            raise InvalidNode("Node uri is required")
        if not isinstance(node_dict["uri"], str):
            raise InvalidNode("Node uri must be a string")
        # Checked before it becomes an RDF term or goes into a query.
        sparql_iri(node_dict["uri"])

        # Work on a shallow copy so we don't mutate the caller's dict
        node_dict = dict(node_dict)
        node_dict.pop("class_uri", None)
        node_uri = node_dict["uri"]

        # Keys the caller actually wants to touch (excluding the identity
        # field). ``None`` here means "clear this predicate".
        touched_keys = [k for k in node_dict.keys() if k != "uri"]

        subjects = {URIRef(node_uri)}

        # Resolve the node class via SPARQL. We need it to map property keys
        # to RDF predicates and to validate non-None values via Pydantic.
        query = self._query(
            get_class_uri_by_uri_query_file, node_uri=sparql_iri(str(node_uri))
        )
        query_result = self.__kg_service.graph_query(query, "text/csv")
        df = pd.read_csv(StringIO(query_result), sep=",")
        if len(df) == 0:
            raise NodeNotFound(
                f"Cannnot find the class of the node {node_uri}. "
                "Try to save the node first if it is a new node."
            )
        # The class loading uses: a mapped one, the most specific (B6.4).
        # The write below is guarded by it.
        class_uri = most_specific_mapped_class(df["class"], uri_class_mapping)
        node_class = uri_class_mapping.get(class_uri)
        if node_class is None:
            raise InvalidNode(
                f"No class of node {node_uri} is registered in "
                f"the supplied uri_class_mapping.",
                "Nodes of this class cannot be updated here",
            )

        # Map each touched key to its RDF predicate, ignoring keys the model
        # doesn't know about. ``MapTo`` predicates expose their forward IRI
        # via ``.value`` (the inverse triple is handled by the serializer).
        touched_predicates: list[tuple[str, URIRef]] = []
        inverse_predicates: list[URIRef] = []
        for key in touched_keys:
            mapped = node_class.mapping.get(key)
            if mapped is None:
                continue
            if isinstance(mapped, MapTo):
                if mapped.inverse is not None:
                    inverse_predicates.append(mapped.inverse)
                mapped = mapped.value
            touched_predicates.append((key, mapped))

        # Build the new (insert) graph from the keys with non-None values.
        # Filtering ``None`` out before instantiation avoids Pydantic
        # rejecting fields whose annotated type is non-optional, and keeps
        # the serialized graph free of triples for unset fields.
        non_none_input = {
            k: v for k, v in node_dict.items() if k == "uri" or v is not None
        }
        try:
            node = node_class(**non_none_input)
        except ValidationError as e:
            # The fields and why, not the values sent (BE-32).
            raise InvalidNode(
                f"Invalid values for the node {node_uri}",
                e.errors(include_url=False, include_input=False, include_context=False),
            ) from None
        try:
            g_full = node.g()
        except Exception as e:
            raise Exception(f"Failed to update the node {node_uri}. Reason: {e}")

        # Restrict the insert graph to only the touched predicates' triples.
        # ``rdf:type`` always emitted by ``node.g()`` is intentionally left
        # out of inserts here: PATCH should not change the type of the node.
        s = URIRef(node_uri)
        g = Graph()
        for _, predicate in touched_predicates:
            for triple in g_full.triples((s, predicate, None)):
                g.add(triple)
        for inverse in inverse_predicates:
            for triple in g_full.triples((None, inverse, s)):
                g.add(triple)
        # A nested node with a uri is a reference: only the link is written,
        # its own triples (class, label, ...) are its own saves' (BE-35). A
        # nested node without one (a blank node) is part of this node, so its
        # triples are written with the link.
        pending = [o for o in g.objects(s, None) if isinstance(o, BNode)]
        owned = set()
        while pending:
            child = pending.pop()
            if child in owned:
                continue
            owned.add(child)
            for triple in g_full.triples((child, None, None)):
                g.add(triple)
                if isinstance(triple[2], BNode):
                    pending.append(triple[2])

        subjects_str = " ".join(sparql_iri(str(sub)) for sub in subjects)

        # Load the old data for the subject so we can compute the diff.
        query = self._query(load_nodes_query_file, nodes_uri=subjects_str)
        query_result_old = self.__kg_service.graph_query(query, "application/x-trig")
        g_old = Graph()
        g_old.parse(data=query_result_old, format="trig")

        # The predicates whose values are replaced: deleted by pattern when
        # the update runs, not from ``g_old``, so a value written since it
        # was read goes too (BE-36). In append mode nothing is deleted: a
        # value inserted again is stored once.
        replaced_predicates = {
            predicate
            for key, predicate in touched_predicates
            if overwrite or node_dict.get(key) is None
        }

        changed = set()
        for key, predicate in touched_predicates:
            before = set(g_old.objects(s, predicate))
            after = set(g.objects(s, predicate))
            if node_dict.get(key) is None:
                differs = bool(before)
            elif overwrite:
                differs = before != after
            else:
                differs = not after <= before
            if differs:
                changed.add(key)

        # Their values are deleted, whatever the update would insert.
        for cls, (triggers, cleared) in (clear_when_changed or {}).items():
            if not (issubclass(node_class, cls) and changed & set(triggers)):
                continue
            for key in cleared:
                predicate = node_class.mapping.get(key)
                if isinstance(predicate, MapTo):
                    predicate = predicate.value
                if predicate is None:
                    continue
                replaced_predicates.add(predicate)
                g.remove((s, predicate, None))

        # Checked and escaped term by term before anything is written.
        insert_data = sparql_triples(g)
        delete_values = ""
        if replaced_predicates:
            delete_values = self._query(
                delete_node_values_query_file,
                node_uri=sparql_iri(str(node_uri)),
                class_uri=sparql_iri(str(class_uri)),
                predicates=" ".join(
                    sparql_iri(str(p)) for p in sorted(replaced_predicates)
                ),
            )

        try:
            query = self._query(
                insert_delete_data_query_file,
                node_uri=sparql_iri(str(node_uri)),
                class_uri=sparql_iri(str(class_uri)),
                insert_data=insert_data,
                delete_values=delete_values,
            )

            query_result = self.__kg_service.graph_update(query)

            if not query_result.ok:
                raise Exception(f"{query_result.content}")

        except Exception as e:
            # self._restore_graph(g_old)
            raise Exception(f"Failed to update the node. Reason: {e}")

        if changed_keys is not None:
            changed_keys.update(changed)
        return query_result.ok

    @staticmethod
    def _predicate(node: RDFModel, key: str) -> URIRef:
        predicate = node.mapping.get(key)
        if predicate is None:
            raise ValueError(f"Unknown field {key!r}")
        if isinstance(predicate, MapTo):
            predicate = predicate.value
        return predicate

    @classmethod
    def _value_triples(cls, node: RDFModel, keys, required: bool = False):
        """The triples of ``node``'s values for ``keys`` and their
        predicates. Values must not be blank nodes (nested objects)."""
        g, predicates = Graph(), []
        if not keys:
            return g, predicates
        subject = URIRef(str(node.uri))
        g_full = node.g()
        for key in keys:
            predicate = cls._predicate(node, key)
            predicates.append(predicate)
            found = list(g_full.triples((subject, predicate, None)))
            if required and not found:
                raise ValueError(f"No value to match for {key!r}")
            for triple in found:
                if isinstance(triple[2], BNode):
                    raise ValueError(f"Field {key!r} holds a nested object")
                g.add(triple)
        return g, predicates

    def update_node_if_matches(
        self,
        node: RDFModel,
        update_keys: list,
        match_keys: list,
        match_text: dict | None = None,
    ) -> bool:
        """Replace the values of ``update_keys`` of ``node`` in the graph
        with ``node``'s, only if the stored node has ``node``'s class and
        ``node``'s values for every key in ``match_keys``; otherwise change
        nothing. ``match_text`` maps further keys to the text (``STR``) of
        the value that must be stored, or to ``None``: no value stored.

        The check and the write are one SPARQL update, so a save that
        changes a matched value cannot fall between them. A key of
        ``update_keys`` that ``node`` has no value for is cleared. Values
        must not be blank nodes (nested objects).
        """
        subject = URIRef(str(node.uri))
        node_iri = sparql_iri(str(subject))
        insert, predicates = self._value_triples(node, update_keys)
        match, _ = self._value_triples(node, match_keys, required=True)
        match.add((subject, RDF.type, URIRef(str(node.class_uri))))
        conditions = []
        for i, (key, text) in enumerate((match_text or {}).items()):
            predicate = sparql_iri(str(self._predicate(node, key)))
            pattern = f"{node_iri} {predicate} ?text{i} ."
            if text is None:
                conditions.append(f"FILTER NOT EXISTS {{ {pattern} }}")
            else:
                conditions.append(
                    f"{pattern} FILTER(STR(?text{i}) = {sparql_literal(text)})"
                )
        query = self._query(
            update_if_matches_query_file,
            node_uri=node_iri,
            predicates=" ".join(sparql_iri(str(p)) for p in predicates),
            insert_data=sparql_triples(insert),
            match_data=sparql_triples(match),
            conditions="\n".join(conditions),
        )
        result = self.__kg_service.graph_update(query)
        if not result.ok:
            raise Exception(f"Failed to update the node. Reason: {result.content}")
        return True

    def update_node_values(
        self, node: RDFModel, keys: list, match_text: dict | None = None
    ) -> bool:
        """Replace the stored values of ``keys`` of ``node`` with ``node``'s,
        in one update that reads and writes no other value of the node and
        writes nothing unless the node is stored with ``node``'s class (and
        the values ``match_text`` names, see :meth:`update_node_if_matches`):
        for writers that change a field or two of a node they loaded, such
        as property values, so an edit made since they loaded it is kept
        (BE-23)."""
        return self.update_node_if_matches(
            node, update_keys=keys, match_keys=[], match_text=match_text
        )

    def add_node_values(self, node: RDFModel, keys: list) -> bool:
        """Add ``node``'s values for ``keys`` to the stored ones."""
        return self._change_node_values(node, add=keys)

    def remove_node_values(self, node: RDFModel, keys: list) -> bool:
        """Remove ``node``'s values for ``keys`` from the stored ones."""
        return self._change_node_values(node, remove=keys)

    def _change_node_values(self, node: RDFModel, add=(), remove=()) -> bool:
        """One update that adds or removes the given values only (such as
        members of a dataspace's published list), and writes nothing unless
        the node is stored with ``node``'s class: other values, including
        values of the same keys, stay as stored when it runs (BE-23)."""
        insert, _ = self._value_triples(node, add)
        delete, _ = self._value_triples(node, remove)
        query = self._query(
            change_node_values_query_file,
            node_uri=sparql_iri(str(node.uri)),
            class_uri=sparql_iri(str(node.class_uri)),
            insert_data=sparql_triples(insert),
            delete_data=sparql_triples(delete),
        )
        result = self.__kg_service.graph_update(query)
        if not result.ok:
            raise Exception(f"Failed to update the node. Reason: {result.content}")
        return True

    def set_connection_status(self, connection_uri: str, is_connected: bool):
        """Set the stored ``isConnected`` of the connection
        ``connection_uri`` in this graph, replacing every stored value.

        One SPARQL update: no other value of the node is read or written, and
        nothing is written unless the connection is stored in this graph when
        the update runs."""
        return self.set_node_flag(
            connection_uri,
            Connection.CLASS_URI,
            Connection.mapping["isConnected"],
            is_connected,
        )

    def set_node_flag(self, node_uri: str, class_uri, predicate, value: bool):
        """Set the boolean ``predicate`` of node ``node_uri`` of class
        ``class_uri`` in this graph (such as a connection's ``isConnected``
        or a deployment's ``isActive``), replacing every stored value.

        One SPARQL update: no other value of the node is read or written, and
        nothing is written unless the node is stored in this graph with that
        class when the update runs."""
        query = self._query(
            set_connection_status_query_file,
            node_uri=sparql_iri(str(node_uri)),
            status_predicate=sparql_iri(str(predicate)),
            status=sparql_term(Literal(bool(value))),
            rdf_type=sparql_iri(str(RDF.type)),
            node_class=sparql_iri(str(class_uri)),
        )
        result = self.__kg_service.graph_update(query)
        if not result.ok:
            raise Exception(f"Failed to set the node status. Reason: {result.content}")
        return True

    @staticmethod
    def _subjects(g: Graph) -> set:
        """The subjects a save of ``g`` replaces, each checked to have a
        class. Blank nodes (models saved without a uri) are new, so they have
        no stored data to replace."""
        subjects = {s for s, _, _ in g if not isinstance(s, BNode)}
        for s in subjects:
            if g.value(s, RDF.type) is None:
                raise Exception(f"Node {s} has no class")
        return subjects

    def _replaceable_as(self, uri, class_uri) -> bool:
        """Whether a save may replace ``uri`` with a node of ``class_uri``
        (``save_node(overwrite=True)``, ``NodeExists.replaceable``): true for
        a URI without a stored class, or when the class it is stored as is
        ``class_uri``. Of several stored classes, that is the one loading
        uses (``most_specific_mapped_class``) in the one mapping (nodes,
        relationships or dataspaces) its mapped classes belong to, whatever
        order the store returns them in (B6.10); of classes none of which is
        mapped, the smallest IRI. A URI with mapped classes of more than one
        mapping is loaded as a different node by each, so no save replaces
        it."""
        classes = self.stored_classes(uri)
        if not classes:
            return True
        mappings = [
            m
            for m in (
                NodeURIClassMapping,
                RelationshipURIClassMapping,
                DataspaceURIClassMapping,
            )
            if any(URIRef(c) in m for c in classes)
        ]
        if len(mappings) > 1:
            return False
        stored = most_specific_mapped_class(classes, mappings[0]) if mappings else None
        return str(stored if stored is not None else min(classes)) == str(class_uri)

    def stored_classes(self, uri) -> set[str]:
        """The classes (``rdf:type``) stored for ``uri`` in the graph."""
        query = self._query(
            get_class_uri_by_uri_query_file, node_uri=sparql_iri(str(uri))
        )
        query_result = self.__kg_service.graph_query(query, "text/csv")
        return set(pd.read_csv(StringIO(query_result), sep=",")["class"])

    def stored_values(
        self, uri, keys, model, uri_class_mapping: dict = NodeURIClassMapping
    ) -> dict | None:
        """Every value stored for each of ``keys`` of node ``uri`` (lists of
        RDF terms), if it is loaded as a ``model`` (its class chosen as
        loading does, ``most_specific_mapped_class``, maps to ``model`` or a
        subclass); None otherwise, also for a node that is not stored."""
        query = self._query(load_node_query_file, node_uri=sparql_iri(str(uri)))
        g = Graph()
        g.parse(
            data=self.__kg_service.graph_query(query, "application/x-trig"),
            format="trig",
        )
        subject = URIRef(str(uri))
        class_uri = most_specific_mapped_class(
            g.objects(subject, RDF.type), uri_class_mapping
        )
        node_class = uri_class_mapping.get(class_uri)
        if node_class is None or not issubclass(node_class, model):
            return None
        return {key: list(g.objects(subject, node_class.mapping[key])) for key in keys}

    def _has_triples(self, uri) -> bool:
        query = self._query(node_has_triples_query_file, node_uri=sparql_iri(str(uri)))
        query_result = self.__kg_service.graph_query(query, "text/csv")
        return len(pd.read_csv(StringIO(query_result), sep=",")) > 0

    def check_new(self, node: RDFModel) -> None:
        """Raise :class:`NodeExists` if the workspace graph holds any triple
        about the node's URI or the URI of a node serialized with it, typed
        or not (references to other nodes don't count): what a save would
        replace (X-01). Callers that check and then save must hold the
        workspace's write lock, so no other request of this backend writes
        the URI in between."""
        self._graph()
        self._check_new(node.g())

    def _check_new(self, g: Graph) -> None:
        taken = sorted(s for s in self._subjects(g) if self._has_triples(s))
        if taken:
            replaceable = all(
                self._replaceable_as(s, g.value(s, RDF.type)) for s in taken
            )
            raise NodeExists((str(s) for s in taken), replaceable=replaceable)

    def save_node(
        self,
        node: RDFModel,
        overwrite: bool = True,
    ) -> bool:
        """Save a node to the knowledge graph. Create a new node if it
        does not exist, update it otherwise.
        This method also update the children nodes if they are serialized in
        the subgraph of the root node.
        Warning: This method will delete attributes of the nodes that are not
        serialized in the subgraph.

        With ``overwrite=False`` it only creates: see :meth:`check_new`.
        """
        # A workspace query: on the root this raises NoWorkspaceGraph before
        # anything is sent, also for a node without a URI (BE-01).
        self._graph()

        g = node.g()
        # Checked and escaped term by term before any query is sent.
        data = sparql_triples(g)
        subjects = self._subjects(g)
        if not overwrite:
            # Nothing is stored under these URIs afterwards.
            self._check_new(g)
        else:
            # Check the type of the subjects in the exising graph,
            # if different return error
            for s in subjects:
                if not self._replaceable_as(s, g.value(s, RDF.type)):
                    # Not replaced: 409 on the create routes (BE-32), as
                    # without overwrite (X-01).
                    raise NodeExists([str(s)], replaceable=False)

        subjects_str = " ".join(sparql_iri(str(s)) for s in subjects)

        # To make sure the the data will be restored in case of failure,
        # we use try/except block
        try:
            if subjects:
                # nodes_uri: the subjects whose old data is deleted first
                query = self._query(
                    insert_delete_query_file, nodes_uri=subjects_str, data=data
                )
            else:
                # only new blank nodes: nothing to replace
                query = self._query(insert_data_query_file, data=data)

            query_result = self.__kg_service.graph_update(query)

            if not query_result.ok:
                raise Exception(f"{query_result.content}")

        except Exception as e:
            # self._restore_graph(g_old)
            raise Exception(f"Failed to save the node. Reason: {e}")

        return query_result.ok

    """ def _restore_graph(self, graph: Graph):
        with open(insert_data_query_file, "r") as f:
            query_template = f.read()
            if "[graph_uri]" in query_template:
                query_template = query_template.replace(
                    "[graph_uri]", str(self._graph())
                )

        graph_data = str(graph.serialize(format="longturtle"))

        # extract the line starting with PREFIX or prefix,
        # and the data without the prefixes
        prefixes = ""
        data = ""
        for line in graph_data.split("\n"):
            if line.startswith("PREFIX") or line.startswith("prefix"):
                prefixes += line + "\n"
            else:
                data += line + "\n"
        query = query_template.replace("[prefixes]", prefixes)
        query = query.replace("[data]", data)
        self.__kg_service.graph_update(query) """

    def get_all_relationship_types(self):
        with open(get_all_relationship_types_query_file, "r") as f:
            try:
                query = f.read()
                query_result = self.__kg_service.graph_query(query, "text/csv")
                df = pd.read_csv(StringIO(query_result), sep=",")
                if df.empty:
                    return []
                else:
                    df.rename(columns={"s": "uri", "d": "description"}, inplace=True)
                    return df.to_dict(orient="records")
            except Exception as e:
                raise Exception(f"Failed to get all relationship types. Reason: {e}")

    def get_node_types(self, uri_class_mapping: dict = NodeURIClassMapping):
        type_uris = " ".join(sparql_iri(str(uri)) for uri in uri_class_mapping)
        query = fill_template(
            _read_query(get_node_types_query_file), types_uri=type_uris
        )
        try:
            query_result = self.__kg_service.graph_query(query, "text/csv")
            df = pd.read_csv(StringIO(query_result), sep=",")

            if df.empty:
                return []
            else:
                df.rename(columns={"s": "uri", "d": "description"}, inplace=True)
                return df.to_dict(orient="records")

        except Exception as e:
            raise Exception(f"Failed to get all node types. Reason: {e}")

    def get_all_relationships(
        self,
        uri_class_mapping: dict = RelationshipURIClassMapping,
        skip: int = 0,
        limit: int = 10,
    ):
        return self.load_nodes_by_class(
            "urn:samm:sindit.sintef.no:1.0.0#AbstractRelationship",
            1,
            uri_class_mapping=uri_class_mapping,
            skip=skip,
            limit=limit,
        )

    def get_relationships_by_node(
        self, node_uri: str, uri_class_mapping: dict = RelationshipURIClassMapping
    ):
        query = self._query(
            get_relationships_by_node_query_file, node_uri=sparql_iri(node_uri)
        )
        query_result = self.__kg_service.graph_query(query, "application/x-trig")
        g = Graph()
        g.parse(data=query_result, format="trig")

        ret = RDFModel.deserialize_graph(
            g,
            None,
            uri_class_mapping=uri_class_mapping,
        )

        nodes = ret.values()
        return nodes

    def get_all_dataspace_node_types(
        self, uri_class_mapping: dict = DataspaceURIClassMapping
    ) -> list:
        return self.get_node_types(
            uri_class_mapping=uri_class_mapping,
        )

    def get_all_dataspace_nodes(
        self,
        uri_class_mapping: dict = DataspaceURIClassMapping,
        skip: int = 0,
        limit: int = 10,
    ) -> list:
        return self.load_all_nodes(
            uri_class_mapping=uri_class_mapping, skip=skip, limit=limit
        )

    def get_dataspace_node_uris(self, after: str = "", limit: int = 10) -> list[str]:
        """URIs of the dataspace nodes after ``after`` in string order, one
        page; an answer that is not a node list raises (``list_node_uris``
        with ``strict``)."""
        return self.list_node_uris(
            DataspaceURIClassMapping, limit=limit, strict=True, after=after
        )

    def get_dataspace_node_by_uri(
        self,
        node_uri: str,
        depth: int = 1,
        uri_class_mapping: dict = DataspaceURIClassMapping,
    ) -> RDFModel:
        """Load a single dataspace node (e.g. ``DataspaceManagement``) by URI.

        Mirrors :meth:`get_relationships_by_node` in style: ``DataspaceManagement``
        is not part of :data:`NodeURIClassMapping` (which is what
        :meth:`load_node_by_uri` uses by default), so deserialization needs the
        ``DataspaceURIClassMapping`` to know which Python class to instantiate.
        """
        ret = self._load_node_optimized(
            node_uri,
            depth=depth,
            uri_class_mapping=uri_class_mapping,
        )
        return ret.get(node_uri)
