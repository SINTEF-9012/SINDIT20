from datetime import datetime
from decimal import Decimal, InvalidOperation
import numbers
from typing import Any, ClassVar, List, Union, get_args, get_type_hints
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from rdflib import RDF, RDFS, XSD, Graph, URIRef
from rdflib.term import BNode, Literal, Node
from typing_extensions import Annotated
import json


class UnknownNodeClass(ValueError):
    """The node has no class the given class mapping can load (or is not in
    the graph read). The API answers 404 for it, as for a node that is not
    stored (BE-32)."""


class PropertyNotSetException(Exception):
    """Required property of RDFModel is not set."""

    pass


class MapTo:
    """Class to represent bidirectional relationships between individuals"""

    def __init__(self, value: Node, inverse: Node = None):
        self.value = value
        self.inverse = inverse


class URIRefNode(BaseModel):
    uri: Annotated[Union[URIRef, str], Field(validate_default=True)]

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    @field_validator("uri", mode="before")
    @classmethod
    def uri_validator(cls, v):
        if isinstance(v, str):
            return URIRef(v)
        return v

    def __str__(self):
        return f"uri: {self.uri}"


_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}


def _to_bool(value: Any) -> bool:
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
    elif isinstance(value, bool) or getattr(value, "dtype", None) == "bool":
        return bool(value)  # also numpy's bool
    elif isinstance(value, numbers.Number) and value in (0, 1):
        return bool(value)
    # Not truthiness: None (SQL NULL), 2 or a list are no booleans.
    raise ValueError("not a boolean")


# Integers with more digits are not converted (they stay text): building
# one from a short text such as "1e999999999" would take time and memory.
_MAX_INT_DIGITS = 4000
_INT_LIMIT = 10**_MAX_INT_DIGITS


def _to_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        # The exact integer the float holds (1e23 is not 10**23).
        if not value.is_integer():  # also inf and nan
            raise ValueError("not an integer")
        number = int(value)
    else:
        # Exact decimal arithmetic: no rounding through a binary float, and
        # a fraction is refused, never truncated.
        try:
            decimal = Decimal(str(value).strip())
        except InvalidOperation:
            raise ValueError("not an integer")
        if decimal.is_zero():
            return 0  # adjusted() counts the exponent of "0e4000"
        if not decimal.is_finite() or decimal.adjusted() >= _MAX_INT_DIGITS:
            raise ValueError("not an integer")
        if decimal != decimal.to_integral_value():
            raise ValueError("not an integer")
        number = int(decimal)
    if abs(number) >= _INT_LIMIT:
        raise ValueError("too many digits")
    return number


def _to_int32(value: Any) -> int:
    number = _to_int(value)
    if not -(2**31) <= number < 2**31:
        raise ValueError("out of the range of xsd:int")
    return number


def _to_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def _to_datetime_stamp(value: Any) -> datetime:
    stamp = _to_datetime(value)
    if stamp.tzinfo is None:
        raise ValueError("xsd:dateTimeStamp needs a time zone")
    return stamp


# The XSD datatypes values are converted to, by exact URI (BE-56).
_XSD_PARSERS = {
    str(XSD.string): str,
    str(XSD.integer): _to_int,
    str(XSD.int): _to_int32,
    str(XSD.float): float,
    str(XSD.double): float,
    str(XSD.boolean): _to_bool,
    str(XSD.dateTime): _to_datetime,
    str(XSD.dateTimeStamp): _to_datetime_stamp,
}
# And to Python types (the hints of model fields).
_PYTHON_PARSERS = {
    str: str,
    int: _to_int,
    float: float,
    bool: _to_bool,
    dict: json.loads,
    datetime: _to_datetime,
}


def mapped_class_uri(g: Graph, ind, uri_class_mapping: dict):
    """The class to load ``ind`` with: one of its ``rdf:type`` classes in
    ``g`` that ``uri_class_mapping`` maps; of several, the one whose model
    extends the models of all the others. None if no class is mapped. The
    list queries list a node with a mapped class, so it loads whatever the
    order of its classes (BE-60)."""
    return most_specific_mapped_class(g.objects(ind, RDF.type), uri_class_mapping)


def most_specific_mapped_class(classes, uri_class_mapping: dict):
    """Of the classes ``classes`` (RDF terms; plain strings are IRIs), the
    one :func:`mapped_class_uri` chooses, also for ``update_node`` (B6.4):
    a mapped one whose model extends the models of all the other mapped
    ones; without one, of the mapped classes no other mapped class extends,
    the smallest IRI, so the choice does not depend on the order the store
    returns them in. A literal is never a class."""
    candidates = sorted(
        {
            c
            for c in (URIRef(c) if type(c) is str else c for c in classes)
            if isinstance(c, URIRef) and c in uri_class_mapping
        },
        key=str,
    )
    models = {c: uri_class_mapping[c] for c in candidates}
    for c in candidates:
        if all(issubclass(models[c], models[d]) for d in candidates):
            return c
    for c in candidates:
        if not any(
            models[d] is not models[c] and issubclass(models[d], models[c])
            for d in candidates
        ):
            return c
    return None


class RDFModel(BaseModel):
    """RDF Model
    Limitations:
    - Type List can only be used for a list of objects except a list
      (e.g., list of lists)
    - List cannot be used in a Union type either (e.g., Union[List[str], List[int]])
    - Dict will be treated as a string in the RDF graph
    - Limited support for data types (int, float, str, bool, dict, datetime,
      list, union)
    """

    CLASS_URI: ClassVar[URIRef] = None

    class_uri: Annotated[Union[URIRef, str], Field(validate_default=True)] = CLASS_URI

    mapping: ClassVar[dict] = None

    uri: Annotated[Union[URIRef, BNode], Field(validate_default=True)] = None
    label: Literal | str = None

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    @field_validator("uri", mode="before")
    @classmethod
    def uri_validator(cls, v):
        if v is None:
            return BNode(str(uuid4()))
        elif isinstance(v, str):
            return URIRef(v)
        return v

    @field_validator("class_uri", mode="before")
    @classmethod
    def class_uri_validator(cls, v):
        # if v is none or empty, set it to cls.CLASS_URI
        if v is None or v == "":
            v = cls.CLASS_URI
        elif isinstance(v, str):
            v = URIRef(v)

        # if v is not the same as cls.CLASS_URI, raise error
        if v != cls.CLASS_URI:
            raise ValueError(f"class_uri must be the same as {cls.__name__}.CLASS_URI")

        return v

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if self.CLASS_URI is None:
            raise PropertyNotSetException(
                f"class_uri in {self.__class__.__name__} class is not defined."
            )
        if self.mapping is None:
            raise PropertyNotSetException(
                f"mapping in {self.__class__.__name__} class is not defined."
            )

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs):
        """Every model maps ``label`` to rdfs:label from its definition on, not
        only once an instance has been created (BE-59): ``update_node`` reads
        the mapping without creating one first."""
        super().__pydantic_init_subclass__(**kwargs)
        if cls.mapping is not None:
            cls.mapping.setdefault("label", RDFS.label)

    """ def assign_constructor_vars(self, local_vars: locals):
        for key, val in local_vars.items():
            if key != "self" and key != "kwargs" and key != "__class__":
                # if isinstance(val, URIRef)
                #   or isinstance(val, BNode)
                #   or isinstance(val, Literal):
                #     new_val = val
                # elif isinstance(val, str):
                #     new_val = Literal(val, datatype=XSD.string)
                # elif isinstance(val, int):
                #     new_val = Literal(val, datatype=XSD.integer)
                # elif isinstance(val, float):
                #     new_val = Literal(val, datatype=XSD.float)
                # elif isinstance(val, bool):
                #     new_val = Literal(val, datatype=XSD.boolean)
                # else:
                #     new_val = val

                # setattr(self, key, new_val)

                self.__setattr__(key, val)

        # Generate a blank node if self.uri is not set.
        if not hasattr(self, "uri"):
            self.uri = BNode(str(uuid4()))

        if hasattr(self, "label"):
            self.mapping["label"] = RDFS.label """

    """def __str__(self):
        if hasattr(self, 'label'):
            return f'<{self.label}>'
        else:
            return f'<{self.uri}>' """

    """def __str__(self):
        visited = set()
        visited.add(self.uri)

        ret_str = f"uri: {self.uri}\n"
        for key, rdf_property in self.mapping.items():
            value = getattr(self, key, None)
            if value is not None:
                # if value is an object of RDFModel, add newline before value
                if isinstance(value, RDFModel):
                    if value.uri not in visited:
                        visited.add(value.uri)
                        ret_str += f"{key}:\n"
                        ret_str += f"{value}\n"

                elif isinstance(value, list) or isinstance(value, tuple):
                    ret_str += f"{key}:\n"
                    for item in value:
                        if isinstance(item, RDFModel):
                            ret_str += f"{item}\n"
                        else:
                            ret_str += f"\t{item}\n"
                else:
                    ret_str += f"{key}: {value}\n"

        # indent the string
        ret_str = "\n".join(["\t" + line for line in ret_str.split("\n")])
        return f"<{self.__class__.__name__}:\n{ret_str}\n>" """

    def __str__(self):
        def _str_helper(obj, visited):
            """Helper function to handle recursion and track visited objects."""
            ret_str = f"uri: {obj.uri}\n"

            for key, rdf_property in obj.mapping.items():
                value = getattr(obj, key, None)
                if value is not None:
                    # If value is an object of RDFModel
                    if isinstance(value, RDFModel):
                        if value.uri not in visited:
                            visited.add(value.uri)
                            ret_str += f"{key}:\n{_str_helper(value, visited)}\n"
                        else:
                            ret_str += f"{key}: <circular reference to {value.uri}>\n"
                    elif isinstance(value, list) or isinstance(value, tuple):
                        ret_str += f"{key}:\n"
                        for item in value:
                            if isinstance(item, RDFModel):
                                if item.uri not in visited:
                                    visited.add(item.uri)
                                    ret_str += f"{_str_helper(item, visited)}\n"
                                else:
                                    ret_str += f"\t<circular reference to {item.uri}>\n"
                            else:
                                ret_str += f"\t{item}\n"
                    else:
                        ret_str += f"{key}: {value}\n"

            ret_str = "\n".join(["\t" + line for line in ret_str.split("\n")])
            return f"<{obj.__class__.__name__}:\n{ret_str}\n>"

        # Initial set of visited URIs
        visited = set()
        visited.add(self.uri)

        # Call the helper function to build the string representation
        ret_str = _str_helper(self, visited)

        # Return the formatted result
        # ret_str = "\n".join(["\t" + line for line in ret_str.split("\n")])
        # return f"<{self.__class__.__name__}:\n{ret_str}\n>"
        return ret_str

    """ def __setattr__(self, name: str, value: Any) -> None:
        if (
            isinstance(value, URIRef)
            or isinstance(value, BNode)
            or isinstance(value, Literal)
        ):
            new_val = value
        elif isinstance(value, str):
            new_val = Literal(value, datatype=XSD.string)
        elif isinstance(value, int):
            new_val = Literal(value, datatype=XSD.integer)
        elif isinstance(value, float):
            new_val = Literal(value, datatype=XSD.float)
        elif isinstance(value, bool):
            new_val = Literal(value, datatype=XSD.boolean)
        else:
            new_val = value

        super().__setattr__(name, new_val) """

    def _process_attr(self, value: Any) -> None:
        if isinstance(value, URIRefNode):
            new_val = value.uri
        elif (
            isinstance(value, URIRef)
            or isinstance(value, BNode)
            or isinstance(value, Literal)
        ):
            new_val = value
        elif isinstance(value, str):
            new_val = Literal(value, datatype=XSD.string)
        # ``bool`` MUST be checked before ``int``: in Python ``bool`` is a
        # subclass of ``int``, so an ``isinstance(value, int)`` check would
        # match first and silently coerce ``True``/``False`` to
        # ``xsd:integer`` instead of ``xsd:boolean``.
        elif isinstance(value, bool):
            new_val = Literal(value, datatype=XSD.boolean)
        elif isinstance(value, int):
            new_val = Literal(value, datatype=XSD.integer)
        elif isinstance(value, float):
            new_val = Literal(value, datatype=XSD.float)
        elif isinstance(value, dict):
            new_val = Literal(json.dumps(value))
        elif isinstance(value, datetime):
            new_val = Literal(value.isoformat(), datatype=XSD.dateTimeStamp)
        else:
            new_val = value

        return new_val

    @staticmethod
    def reverse_to_type(value: Any, value_type_hint: Any) -> Any:
        """Convert ``value`` to the type ``value_type_hint`` names: an XSD
        datatype URI, matched exactly, or a Python type (BE-56). JSON
        structures (dict, list) are returned unchanged, so they are stored as
        JSON. A value without a known type, or that does not convert (such as
        2.5 for an integer), becomes its text."""
        if isinstance(value, (dict, list, tuple)):
            return value
        if isinstance(value_type_hint, type):
            parse = _PYTHON_PARSERS.get(value_type_hint)
        else:
            parse = _XSD_PARSERS.get(str(value_type_hint))
        if parse is None:
            return str(value)
        try:
            return parse(value)
        except (ValueError, TypeError, OverflowError):
            return str(value)

    @staticmethod
    def typed_literal(value: Any, data_type: Any) -> Any:
        """``reverse_to_type(value, data_type)``; a value that converted to
        the XSD datatype ``data_type`` is returned as a literal of exactly
        that datatype (an xsd:double stays xsd:double, an xsd:dateTime is not
        written as xsd:dateTimeStamp). Anything else as ``reverse_to_type``
        returns it."""
        converted = RDFModel.reverse_to_type(value, data_type)
        # The parsers of the other types never return text: text is the
        # fallback of a value that did not convert.
        if (
            data_type is None
            or str(data_type) not in _XSD_PARSERS
            or isinstance(converted, (str, dict, list, tuple))
        ):
            return converted
        return Literal(converted, datatype=URIRef(str(data_type)))

    def _reverse_attr(value: Any, value_type_hint: Any) -> None:
        new_val = value
        if isinstance(value, Literal):
            if value.datatype == XSD.string:
                new_val = str(value)
            elif value.datatype == XSD.integer:
                new_val = int(value)
            elif value.datatype == XSD.float:
                new_val = float(value)
            elif value.datatype == XSD.boolean:
                new_val = bool(value)
            elif value.datatype == XSD.dateTimeStamp or value.datatype == XSD.dateTime:
                new_val = datetime.fromisoformat(value)
            else:
                # If the type hint is a Union or | type,
                # we process each option in reverse order
                if hasattr(value_type_hint, "__args__"):
                    # Get all the types from the Union or | type
                    type_options = get_args(value_type_hint)

                    # Process the types in reverse order
                    for type_option in type_options:
                        try:
                            if type_option == str:
                                new_val = str(value)
                                break
                            elif type_option == int:
                                new_val = int(value)
                                break
                            elif type_option == float:
                                new_val = float(value)
                                break
                            elif type_option == bool:
                                new_val = bool(value)
                                break
                            elif type_option == dict:
                                new_val = json.loads(value)
                                break
                            elif type_option == datetime:
                                new_val = datetime.fromisoformat(value)
                                break
                            # Add more type conversions if needed
                        except Exception:
                            continue

                else:
                    new_val = RDFModel.reverse_to_type(value, value_type_hint)

        return new_val

    def g(self) -> Graph:
        """Lazy load the rdflib.Graph object."""
        self.rdf()
        return self._g

    """ def _add(self, s: Node, p: Node, o: Node):
        if isinstance(p, URIRef):
            self._g.add((s, p, o))
        elif isinstance(p, MapTo):
            self._g.add((s, p.value, o))
            self._g.add((o, p.inverse, s))
        else:
            raise TypeError(f"Unexpected type {type(p)} for value {p}") """

    def _add(self, s: Node, p: Node, o: Node, g: Graph):
        if isinstance(p, URIRef):
            g.add((s, p, o))
        elif isinstance(p, MapTo):
            g.add((s, p.value, o))
            g.add((o, p.inverse, s))
        else:
            raise TypeError(f"Unexpected type {type(p)} for value {p}")

    """ def rdf(self, format: str = "turtle") -> str:
        # Set/reset g
        self._g = Graph()

        # if it is the basemodel, return empty graph
        if self.class_uri == RDFModel.CLASS_URI:
            return self._g.serialize(format=format)

        self._g.add((self.uri, RDF.type, self.class_uri))
        for key, rdf_property in self.mapping.items():
            value = getattr(self, key, None)
            value = self._process_attr(value)
            # Check for optional values and skip if they are None.
            if value is not None:
                if isinstance(value, RDFModel):
                    self._add(self.uri, rdf_property, value.uri)
                    # if type(value.uri) == BNode:
                    #     self._g += value.g
                    self._g += value.g()
                elif isinstance(value, list) or isinstance(value, tuple):
                    for item in value:
                        item = self._process_attr(item)
                        if isinstance(item, RDFModel):
                            self._add(self.uri, rdf_property, item.uri)
                            # if type(item.uri) == BNode:
                            #     self._g += item.g
                            self._g += item.g()
                        elif isinstance(item, URIRef):
                            self._add(self.uri, rdf_property, item)
                        else:
                            raise TypeError(
                                f"Unexpected type {type(item)} for value {item}"
                            )
                elif isinstance(value, Literal) or isinstance(value, URIRef):
                    self._add(self.uri, rdf_property, value)
                else:
                    raise TypeError(f"Unexpected type {type(value)} for value {value}")
        return self._g.serialize(format=format) """

    def rdf(self, format: str = "turtle") -> str:
        # Initialize the graph
        self._g = Graph()

        # Track visited URIs to prevent infinite recursion
        visited = set()

        def _add_to_graph(obj: RDFModel, g: Graph, visited: set):
            if obj.uri in visited:
                return  # Skip if already processed (circular reference)

            visited.add(obj.uri)  # Mark the object as visited

            g.add((obj.uri, RDF.type, obj.class_uri))

            for key, rdf_property in obj.mapping.items():
                value = getattr(obj, key, None)
                value = obj._process_attr(value)

                if value is not None:
                    if isinstance(value, RDFModel):
                        obj._add(obj.uri, rdf_property, value.uri, g)

                        _add_to_graph(
                            value, g, visited
                        )  # Recursively add nested RDFModel
                    elif isinstance(value, list) or isinstance(value, tuple):
                        for item in value:
                            item = obj._process_attr(item)
                            if isinstance(item, RDFModel):
                                obj._add(obj.uri, rdf_property, item.uri, g)

                                _add_to_graph(
                                    item, g, visited
                                )  # Recursively add nested RDFModel
                            elif isinstance(item, URIRef):
                                obj._add(obj.uri, rdf_property, item, g)
                            elif isinstance(item, Literal):  # New, need to be tested!
                                obj._add(obj.uri, rdf_property, item, g)
                            else:
                                raise TypeError(
                                    f"Unexpected type {type(item)} for value {item}"
                                )
                    elif isinstance(value, Literal) or isinstance(value, URIRef):
                        obj._add(obj.uri, rdf_property, value, g)
                    else:
                        raise TypeError(
                            f"Unexpected type {type(value)} for value {value}"
                        )

        # Add this object and its related objects to the graph
        _add_to_graph(self, self._g, visited)

        # Return the serialized graph
        return self._g.serialize(format=format)

    def deserialize(
        g: Graph,
        node_class=None,
        node_uri: URIRef = None,
        class_uri: URIRef = None,
        created_individuals: dict = {},
        uri_class_mapping: dict = {},
    ):
        # if len(g) <= 0:
        #    raise ValueError("Graph is empty.")

        # for rdf triple in g
        return_individuals = created_individuals
        if return_individuals is None or return_individuals == {}:
            return_individuals = {}

        if node_uri is None and class_uri is None:
            raise ValueError("node_uri or class_uri must be set")

        if node_uri is not None:
            individuals = [node_uri]
            # get class_uri from the graph
            if node_class is None:
                class_uri = mapped_class_uri(g, node_uri, uri_class_mapping)
                node_class = uri_class_mapping.get(class_uri)

        elif class_uri is not None:
            individuals = [ind for ind, _, _ in g.triples((None, RDF.type, class_uri))]
            if node_class is None:
                node_class = uri_class_mapping.get(class_uri)

        if node_class is None:
            raise UnknownNodeClass(
                "Cannot determine node_class from class_uri "
                "or node_uri. "
                "Either the class_uri is not defined in the model "
                "or the node does not exist "
                "in the knowledge graph"
            )

        for ind in individuals:
            # for ind, _, _ in g.triples(None, RDF.type, class_uri):
            if str(ind) not in return_individuals:
                new_ind = node_class(uri=ind)
                return_individuals[str(ind)] = new_ind

                for att_name, att_uri in node_class.mapping.items():
                    if isinstance(att_uri, MapTo):
                        att_uri = att_uri.value
                    # att_value = g.value(subject=ind, predicate=att_uri)
                    att_value = [
                        value for _, _, value in g.triples((ind, att_uri, None))
                    ]

                    if att_value is not None:
                        return_individuals = RDFModel._set_att_from_graph(
                            new_ind,
                            g,
                            ind,
                            att_name,
                            att_value,
                            return_individuals,
                            uri_class_mapping,
                        )

        return return_individuals

    def deserialize_graph(
        g: Graph,
        created_individuals: dict = {},
        uri_class_mapping: dict = {},
    ):
        return_individuals = created_individuals
        if return_individuals is None or return_individuals == {}:
            return_individuals = {}

        individuals = [ind for ind, _, _ in g.triples((None, RDF.type, None))]
        for ind in individuals:
            class_uri = mapped_class_uri(g, ind, uri_class_mapping)
            node_class = uri_class_mapping.get(class_uri)
            if node_class is None:
                continue

            return_individuals = RDFModel.deserialize(
                g,
                node_class,
                ind,
                class_uri,
                return_individuals,
                uri_class_mapping,
            )

        return return_individuals

    def _set_obj_att(ind_obj, att_name, att_value):
        att_type_hint = get_type_hints(ind_obj.__class__).get(att_name)

        try:
            new_att_value = RDFModel._reverse_attr(att_value, att_type_hint)
        except Exception:
            new_att_value = att_value

        if att_type_hint is not None:
            if "__origin__" in dir(att_type_hint) and (
                att_type_hint.__origin__ == list or att_type_hint.__origin__ == List
            ):
                # get the exising value
                existing_value = getattr(ind_obj, att_name, None)
                # if the existing value is not None
                if existing_value is not None:
                    # append the new value to the existing value
                    setattr(ind_obj, att_name, existing_value + [new_att_value])
                # if the existing value is None
                else:
                    # set the value as a list
                    setattr(ind_obj, att_name, [new_att_value])
            else:
                # Scalar field: always replace (never accumulate non-List fields)
                setattr(ind_obj, att_name, new_att_value)

        else:
            # No type hint: accumulate (unknown if scalar or multi-valued)
            existing_value = getattr(ind_obj, att_name, None)
            if existing_value is not None:
                if not isinstance(existing_value, list):
                    existing_value = [existing_value]
                setattr(ind_obj, att_name, existing_value + [new_att_value])
            else:
                setattr(ind_obj, att_name, new_att_value)

    def _set_att_from_graph(
        ind_obj,
        g: Graph,
        ind: URIRef,
        att_name: str,
        att_value: Any,
        created_individuals: dict = {},
        uri_class_mapping: dict = {},
    ):
        return_individuals = created_individuals

        # value = g.value(subject=ind, predicate=att_uri)

        # if value is not None:
        value = att_value
        if isinstance(value, Literal):
            RDFModel._set_obj_att(ind_obj, att_name, value)
        elif isinstance(value, URIRef) or isinstance(value, BNode):
            if str(value) in return_individuals:
                RDFModel._set_obj_att(ind_obj, att_name, return_individuals[str(value)])
            else:
                new_node_uri = value
                new_node_class_uri = mapped_class_uri(g, value, uri_class_mapping)
                if new_node_class_uri is not None:
                    new_node_class = uri_class_mapping.get(new_node_class_uri)
                    new_node_class_uri = URIRef(new_node_class_uri)
                    return_individuals = RDFModel.deserialize(
                        g,
                        new_node_class,
                        new_node_uri,
                        new_node_class_uri,
                        return_individuals,
                        uri_class_mapping,
                    )
                    if str(value) in return_individuals:
                        RDFModel._set_obj_att(
                            ind_obj, att_name, return_individuals[str(value)]
                        )
                    else:
                        raise ValueError(
                            "Could not create object for {value} with class "
                            "{new_node_class_uri}"
                        )
                else:
                    # Instead of setting value to URIRef, create a URIRefNode
                    value = URIRefNode(uri=value)
                    RDFModel._set_obj_att(ind_obj, att_name, value)

        elif isinstance(value, list):
            for item in value:
                return_individuals = RDFModel._set_att_from_graph(
                    ind_obj,
                    g,
                    ind,
                    att_name,
                    item,
                    return_individuals,
                    uri_class_mapping,
                )
        else:
            raise TypeError(f"Unexpected type {type(value)} for value {value}")

        return return_individuals
