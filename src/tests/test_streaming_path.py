"""Streaming paths are declarative lookups and are never evaluated as code.

Before this fix, an MQTT streaming property whose streamingPath was neither a
slash path nor a top-level key was passed to eval(), so any user who could save
a streaming property could run Python in the backend.

Decision 19 in the fix plan: any text without control characters is a literal
lookup path; expression-style paths are accepted on save but never match.
"""

import builtins
import json
import logging

import pytest

from sindit.connectors.property_mqtt import MQTTProperty
from sindit.connectors.streaming_path import (
    InvalidStreamingPath,
    check_streaming_paths,
    extract_by_path,
    validate_streaming_path,
)
from sindit.knowledge_graph.graph_model import AbstractAsset, StreamingProperty

MESSAGE = {
    "temperature": 21.5,
    "sensor": {"readings": [{"value": 1}, {"value": 2}], "unit": "C"},
    "Temp C": 7,
    "temperature[°C]": 22,
    "data['temperature']": "a literal key, not an expression",
}


@pytest.fixture
def no_eval(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("eval() must never be called for a streaming path")

    monkeypatch.setattr(builtins, "eval", forbidden)


# --- lookups -----------------------------------------------------------------


@pytest.mark.parametrize(
    "path, expected",
    [
        ("temperature", 21.5),
        ("sensor/unit", "C"),
        ("sensor/readings/1/value", 2),
        ("Temp C", 7),
        ("temperature[°C]", 22),
        ("data['temperature']", "a literal key, not an expression"),
    ],
)
def test_lookup_paths_extract_values(path, expected, no_eval):
    assert extract_by_path(MESSAGE, path) == expected
    assert extract_by_path(json.dumps(MESSAGE), path) == expected


@pytest.mark.parametrize(
    "path",
    [
        "missing",
        "sensor/missing",
        "sensor/readings/5/value",
        "sensor/readings/x",
        "sensor/readings/²",  # isdigit() but not an ASCII index
        "sensor/readings/" + "9" * 5000,  # would make int() raise
    ],
)
def test_missing_or_unusable_segments_return_none(path):
    assert extract_by_path(MESSAGE, path) is None


def test_non_json_payload_returns_none():
    assert extract_by_path("not json", "temperature") is None


# --- validation --------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["temperature[°C]", "data['x'][0]", "a.b", "sensor/readings/0/value", "Temp C"],
)
def test_any_printable_text_is_a_valid_literal_path(path):
    validate_streaming_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "   ",
        "sensor//unit",
        "/sensor",
        "sensor/",
        "line\nbreak",
        "del\x7fchar",  # C0 range ends at U+001F; DEL is U+007F
        "next\u0085line",  # C1 control
        "zero​width",  # format character
        None,
        5,
        True,
    ],
)
def test_empty_control_or_non_string_paths_are_rejected(path):
    with pytest.raises(InvalidStreamingPath):
        validate_streaming_path(path)


# --- request bodies (what the endpoints check before writing) ---------------


def test_body_check_finds_nested_paths_in_plain_dicts():
    body = {
        "uri": "http://x/asset",
        "assetProperties": [{"uri": "http://x/p", "streamingPath": "a//b"}],
    }
    with pytest.raises(InvalidStreamingPath):
        check_streaming_paths(body)


def test_body_check_finds_nested_paths_in_models():
    asset = AbstractAsset(
        uri="http://x/asset",
        assetProperties=[StreamingProperty(uri="http://x/p", streamingPath="a\x00b")],
    )
    with pytest.raises(InvalidStreamingPath):
        check_streaming_paths(asset)


@pytest.mark.parametrize("value", [5, True, {"x": 1}])
def test_body_check_rejects_non_string_paths(value):
    with pytest.raises(InvalidStreamingPath):
        check_streaming_paths({"uri": "http://x/p", "streamingPath": value})


@pytest.mark.parametrize(
    "body",
    [
        {"uri": "http://x/p"},  # omitted
        {"uri": "http://x/p", "streamingPath": None},  # explicit null
        {"uri": "http://x/p", "streamingPath": "sensor/unit"},
        StreamingProperty(uri="http://x/p", streamingPath="temperature[°C]"),
        StreamingProperty(uri="http://x/p"),
    ],
)
def test_body_check_accepts_valid_missing_and_null_paths(body):
    check_streaming_paths(body)


# --- the MQTT property -------------------------------------------------------


def test_property_never_evaluates_the_path(no_eval):
    prop = MQTTProperty(uri="http://x/p", topic="t", path_or_code="data.clear()")
    data = {"temperature": 1}
    assert prop._extract_value_from_json(data, prop.path_or_code) is None
    assert data == {"temperature": 1}  # not evaluated: the message is unchanged


class FakeMQTT:
    def __init__(self, payload, timestamp=1):
        self.payload, self.timestamp = payload, timestamp

    def get_messages(self):
        return {"t": {"timestamp": self.timestamp, "payload": self.payload}}


def _property(monkeypatch, path):
    written = []
    prop = MQTTProperty(uri="http://x/p", topic="t", path_or_code=path)
    monkeypatch.setattr(
        prop,
        "update_property_value_to_kg",
        lambda uri, value, ts: written.append(value),
    )
    return prop, written


def test_update_value_writes_the_extracted_value(monkeypatch, no_eval):
    prop, written = _property(monkeypatch, "sensor/readings/0/value")
    prop.update_value(FakeMQTT(json.dumps(MESSAGE)))
    assert written == [1]


def test_expression_path_writes_nothing_and_warns_once(monkeypatch, no_eval, caplog):
    prop, written = _property(monkeypatch, "data['sensor']['unit']")
    with caplog.at_level(logging.WARNING):
        for ts in (1, 2, 3):
            prop.update_value(FakeMQTT(json.dumps(MESSAGE), timestamp=ts))
    assert written == []
    warnings = [r for r in caplog.records if "never evaluated" in r.getMessage()]
    assert len(warnings) == 1
