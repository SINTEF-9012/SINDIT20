"""Streaming paths are declarative lookups and are never evaluated as code.

Before this fix, an MQTT streaming property whose streamingPath was neither a
slash path nor a top-level key was passed to eval(), so any user who could save
a streaming property could run Python in the backend.
"""

import builtins
import json

import pytest

from sindit.connectors.property_mqtt import MQTTProperty
from sindit.connectors.streaming_path import (
    InvalidStreamingPath,
    extract_by_path,
    validate_streaming_path,
)

MESSAGE = {
    "temperature": 21.5,
    "sensor": {"readings": [{"value": 1}, {"value": 2}], "unit": "C"},
    "Temp C": 7,
}


@pytest.fixture
def no_eval(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("eval() must never be called for a streaming path")

    monkeypatch.setattr(builtins, "eval", forbidden)


@pytest.mark.parametrize(
    "path, expected",
    [
        ("temperature", 21.5),
        ("sensor/unit", "C"),
        ("sensor/readings/1/value", 2),
        ("Temp C", 7),
    ],
)
def test_lookup_paths_still_extract_values(path, expected):
    assert extract_by_path(MESSAGE, path) == expected
    assert extract_by_path(json.dumps(MESSAGE), path) == expected


@pytest.mark.parametrize(
    "path",
    ["missing", "sensor/missing", "sensor/readings/5/value", "sensor/readings/x"],
)
def test_missing_path_returns_none(path):
    assert extract_by_path(MESSAGE, path) is None


def test_non_json_payload_returns_none():
    assert extract_by_path("not json", "temperature") is None


@pytest.mark.parametrize(
    "path",
    [
        "data['temperature']",
        "data.update({'x': 1})",
        "__import__('os').getpid()",
        "sensor//unit",
        "/sensor",
        "",
        "   ",
        "a;b",
        "line\nbreak",
        None,
    ],
)
def test_code_like_or_malformed_paths_are_rejected(path):
    with pytest.raises(InvalidStreamingPath):
        validate_streaming_path(path)


def test_property_never_evaluates_the_path(no_eval):
    prop = MQTTProperty(uri="http://x/p", topic="t", path_or_code="data.clear()")
    data = dict(MESSAGE)
    assert prop._extract_value_from_json(data, prop.path_or_code) is None
    assert data == MESSAGE  # not evaluated: the message is unchanged


class FakeMQTT:
    def __init__(self, payload):
        self.payload = payload

    def get_messages(self):
        return {"t": {"timestamp": 1, "payload": self.payload}}


def _written_values(monkeypatch, path, payload):
    written = []
    prop = MQTTProperty(uri="http://x/p", topic="t", path_or_code=path)
    monkeypatch.setattr(
        prop,
        "update_property_value_to_kg",
        lambda uri, value, ts: written.append(value),
    )
    prop.update_value(FakeMQTT(payload))
    return written


def test_update_value_writes_the_extracted_value(monkeypatch, no_eval):
    assert _written_values(
        monkeypatch, "sensor/readings/0/value", json.dumps(MESSAGE)
    ) == [1]


def test_update_value_with_code_path_writes_nothing(monkeypatch, no_eval):
    assert (
        _written_values(monkeypatch, "data['temperature']", json.dumps(MESSAGE)) == []
    )
