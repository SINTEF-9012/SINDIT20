"""Streaming paths: which value of a JSON message a streaming property reads.

A streaming path is a declarative lookup, never code. It is either a single key
(``temperature``) or slash-separated segments (``sensor/readings/0/value``). Each
segment is a dict key; on a list, a segment of digits is an index.
"""

import json

# Characters that only make sense in code, not in a lookup path. A path
# containing them was written for the old eval() fallback, which is gone.
_FORBIDDEN = set("()[]{}'\"\\;`")


class InvalidStreamingPath(ValueError):
    """The streaming path is not a plain key or slash-separated lookup path."""


def validate_streaming_path(path) -> None:
    """Raise InvalidStreamingPath unless ``path`` is a plain lookup path."""
    if not isinstance(path, str) or not path.strip():
        raise InvalidStreamingPath("streamingPath must be a non-empty string")
    if any(ch in _FORBIDDEN or ord(ch) < 32 for ch in path):
        raise InvalidStreamingPath(
            "streamingPath must be a key or a slash-separated path such as "
            "'sensor/readings/0/value'; expressions are not supported"
        )
    if "__" in path:
        raise InvalidStreamingPath("streamingPath must not contain '__'")
    if any(segment == "" for segment in path.split("/")):
        raise InvalidStreamingPath("streamingPath must not contain empty segments")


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
        elif (
            isinstance(value, list) and segment.isdigit() and int(segment) < len(value)
        ):
            value = value[int(segment)]
        else:
            return None
    return value
