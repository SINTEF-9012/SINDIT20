"""Streaming paths: which value of a JSON message a streaming property reads.

A streaming path is a declarative lookup, never code. It is either a single key
(``temperature``, ``temperature[°C]``) or slash-separated segments
(``sensor/readings/0/value``). Each segment is a literal dict key; on a list, a
segment of ASCII digits is an index. Paths are never evaluated: a path written
as an expression (the old ``eval()`` style) is just a key that doesn't match.
"""

import json
import unicodedata

from pydantic import BaseModel

# A list index longer than this can't address a real message and could make
# int() raise on very long digit strings.
_MAX_INDEX_DIGITS = 9


class InvalidStreamingPath(ValueError):
    """The streaming path is not a usable lookup path."""


def validate_streaming_path(path) -> None:
    """Raise InvalidStreamingPath unless ``path`` is a usable lookup path.

    Any text is a literal key; only empty paths, empty segments and control or
    other non-printing characters (Unicode category C*) are rejected.
    """
    if not isinstance(path, str) or not path.strip():
        raise InvalidStreamingPath("streamingPath must be a non-empty string")
    if any(unicodedata.category(ch).startswith("C") for ch in path):
        raise InvalidStreamingPath(
            "streamingPath must not contain control or non-printing characters"
        )
    if any(segment == "" for segment in path.split("/")):
        raise InvalidStreamingPath("streamingPath must not contain empty segments")


def check_streaming_paths(node) -> None:
    """Validate every streamingPath in a request body, including nested nodes.

    ``node`` is a pydantic model or a plain dict/list (the generic update
    endpoint). A missing or ``None`` streamingPath is allowed (the field is
    optional). Raises InvalidStreamingPath on the first invalid path.
    """
    seen = set()

    def walk(value):
        if isinstance(value, (BaseModel, dict, list, tuple)):
            if id(value) in seen:
                return
            seen.add(id(value))
        if isinstance(value, BaseModel):
            items = (
                (name, getattr(value, name, None)) for name in type(value).model_fields
            )
        elif isinstance(value, dict):
            items = value.items()
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)
            return
        else:
            return
        for key, child in items:
            if key == "streamingPath":
                if child is not None:
                    validate_streaming_path(child)
            else:
                walk(child)

    walk(node)


def _index(segment: str):
    if not (segment.isascii() and segment.isdigit()):
        return None
    if len(segment) > _MAX_INDEX_DIGITS:
        return None
    return int(segment)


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
