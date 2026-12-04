"""Streaming paths: which value of a JSON message a streaming property reads.

A streaming path is a declarative lookup, never code. It is either a single key
(``temperature``, ``temperature[°C]``) or slash-separated segments
(``sensor/readings/0/value``). Each segment is a literal dict key; on a list, a
segment of ASCII digits is an index. Paths are never evaluated: a path written
as an expression (the old ``eval()`` style) is just a literal key, which matches
only a key with exactly that text.
"""

import json
import typing
import unicodedata

from pydantic import BaseModel

from sindit.common.semantic_knowledge_graph.rdf_model import RDFModel

# A list index longer than this can't address a real message and could make
# int() raise on very long digit strings.
_MAX_INDEX_DIGITS = 9

_REJECTED_CATEGORIES = {"Cc", "Cs"}


class InvalidStreamingPath(ValueError):
    """The streaming path is not a usable lookup path."""


def validate_streaming_path(path) -> None:
    """Raise InvalidStreamingPath unless ``path`` is a usable lookup path.

    Any text is a literal key (decision 19); only empty paths, empty segments,
    control characters (Unicode Cc) and lone surrogates (Cs) are rejected.
    Private-use and format characters are allowed: they can be part of real keys.
    """
    if not isinstance(path, str) or not path.strip():
        raise InvalidStreamingPath("streamingPath must be a non-empty string")
    if any(unicodedata.category(ch) in _REJECTED_CATEGORIES for ch in path):
        raise InvalidStreamingPath("streamingPath must not contain control characters")
    if any(segment == "" for segment in path.split("/")):
        raise InvalidStreamingPath("streamingPath must not contain empty segments")


def _has_model(annotation) -> bool:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return True
    return any(_has_model(arg) for arg in typing.get_args(annotation))


def _subclasses(cls):
    for sub in cls.__subclasses__():
        yield sub
        yield from _subclasses(sub)


def _node_fields() -> set:
    """Names of fields that hold KG nodes (or lists of them), by schema.

    Taken from the RDF models' type annotations: a field whose type includes a
    pydantic model (e.g. ``assetProperties``) holds nodes; literal, string and
    dict fields (e.g. ``propertyValue``) hold opaque values.
    """
    return {
        name
        for cls in _subclasses(RDFModel)
        for name, field in cls.model_fields.items()
        if _has_model(field.annotation)
    }


def check_streaming_paths(node) -> None:
    """Validate every streamingPath in a request body, including nested nodes.

    ``node`` is a pydantic model or the plain dict of the generic update
    endpoint (whose top level is a node). Only node-valued fields, by schema,
    are followed, whatever their content looks like; opaque values are never
    searched. A missing or ``None`` streamingPath is allowed. Raises
    InvalidStreamingPath.
    """
    node_fields = _node_fields()
    seen = set()

    def visit(value):
        if id(value) in seen:
            return
        seen.add(id(value))
        if isinstance(value, BaseModel):
            items = [(n, getattr(value, n, None)) for n in type(value).model_fields]
        else:
            items = list(value.items())
        for key, child in items:
            if key == "streamingPath":
                if child is not None:
                    validate_streaming_path(child)
            elif key in node_fields:
                children = child if isinstance(child, (list, tuple)) else [child]
                for item in children:
                    if isinstance(item, (BaseModel, dict)):
                        visit(item)

    if isinstance(node, (BaseModel, dict)):
        visit(node)


def _index(segment: str):
    """A list index from ASCII digits; leading zeroes don't count to the limit."""
    if not (segment.isascii() and segment.isdigit()):
        return None
    digits = segment.lstrip("0") or "0"
    if len(digits) > _MAX_INDEX_DIGITS:
        return None
    return int(digits)


def extract_by_path(data, path):
    """Return the value at ``path`` in ``data`` (a dict/list or a JSON string).

    Returns None when the path is invalid, the data isn't JSON, or a segment is
    missing. Never evaluates the path.
    """
    try:
        validate_streaming_path(path)
    except InvalidStreamingPath:
        return None
    if isinstance(data, (str, bytes, bytearray)):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    value = data
    for segment in path.split("/"):
        if isinstance(value, dict) and segment in value:
            value = value[segment]
            continue
        index = _index(segment) if isinstance(value, list) else None
        if index is not None and index < len(value):
            value = value[index]
        else:
            return None
    return value
