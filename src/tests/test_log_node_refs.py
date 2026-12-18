"""No usernames in log lines: node URIs (B12.1).

Clients build node URIs from their workspace's prefix
(``<KG_NS><graph_name(username)>/<workspace>/...``), so a log line that
printed a connection's, a property's, an AI node's or a dataspace's URI
printed its owner's username and often the workspace name (B4.2: no
usernames in the log). Log lines name a node by ``node_ref`` instead, a
SHA-256 prefix that is the same in every line.

- A static check over ``src/sindit``: no value of a log call (its message,
  an f-string part, an argument, a concatenated part) names a URI, a graph
  or an S3 object key unless through ``node_ref`` (or ``account_ref``,
  ``redact_url``).
- The lines of the smoke test of develop d80bb9b (MQTT attach, connect and
  stop, a dataspace's start, sync, unpublish and stop), run on stand-ins
  with a username-bearing URI, carry no username or workspace name (the
  background start of ``setup_connectors`` needs the API's environment:
  the static check covers it).
"""

import ast
import hashlib
import logging
import re
import types
from pathlib import Path

import pytest

from sindit.connectors import connector_mqtt
from sindit.connectors.connector_mqtt import MQTTConnector
from sindit.connectors.property_mqtt import MQTTProperty
from sindit.util.log import node_ref

import tests.test_edc_agreements_kept as edc_test

from .test_edc_agreements_kept import StandInEDC, _connector, _offer

SRC = Path(__file__).resolve().parents[1] / "sindit"

USERNAME = "smoke-user-b12"
WORKSPACE = "NordicTestLab"
PREFIX = f"http://sindit.sintef.no/2.0#{USERNAME}/{WORKSPACE}/"

_LEVELS = {"debug", "info", "warning", "error", "critical", "log", "exception"}
# Calls that make a logged value safe: a reference, a URL without user info
# and query (endpoints, not nodes), an EDC asset id (a SHA-256 prefix).
_SAFE_CALLS = {
    "node_ref",
    "account_ref",
    "redact_url",
    "_asset_id",
    "id_for_log",
    "path_for_log",
}
# Identifiers that hold a node URI, a workspace graph or a registry key made
# of them, an S3 object key (a client's file name), or an EDC id (an EDC
# answer can hold any id).
_RISKY = re.compile(r"uri|graph|_id$", re.IGNORECASE)
_RISKY_EXACT = {"key", "listed"}


def _is_log_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "log_error"
    return (
        isinstance(func, ast.Attribute)
        and func.attr in _LEVELS
        and isinstance(func.value, ast.Name)
        and func.value.id == "logger"
    )


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _unsafe_names(expr: ast.AST):
    """Identifiers in ``expr`` that name a URI, outside a safe call."""
    if isinstance(expr, ast.Call) and _call_name(expr) in _SAFE_CALLS:
        return
    if isinstance(expr, ast.comprehension):
        return  # what is iterated is not logged; the element (``elt``) is
    if isinstance(expr, ast.IfExp):
        # The condition is not logged; either value is.
        yield from _unsafe_names(expr.body)
        yield from _unsafe_names(expr.orelse)
        return
    name = None
    if (
        isinstance(expr, ast.Call)
        and _call_name(expr) == "getattr"
        and len(expr.args) >= 2
        and isinstance(expr.args[1], ast.Constant)
        and isinstance(expr.args[1].value, str)
    ):
        name = expr.args[1].value  # getattr(node, "uri", None)
    elif isinstance(expr, ast.Name):
        name = expr.id
    elif isinstance(expr, ast.Attribute):
        name = expr.attr
    if name is not None and (_RISKY.search(name) or name in _RISKY_EXACT):
        yield name
        return
    # Otherwise ``getattr``'s object and default are looked at as usual.
    for child in ast.iter_child_nodes(expr):
        yield from _unsafe_names(child)


def _unsafe_log_values():
    found = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and _is_log_call(node)):
                continue
            values = list(node.args)
            if _call_name(node) == "log_error":
                values = values[:1] + values[2:]  # not the exception itself
            if path.name == "log.py":
                continue  # the helpers themselves pass ``*args`` on
            for value in values:
                for name in _unsafe_names(value):
                    found.append(f"{path.relative_to(SRC)}:{node.lineno}: {name}")
    return found


def test_no_log_call_names_a_uri_without_node_ref():
    assert _unsafe_log_values() == []


def test_the_static_check_finds_a_uri_in_any_form():
    sources = [
        'logger.info(f"Connector {self.uri} stopped")',
        'logger.info("Connector " + self.uri + " stopped")',
        'logger.info("Connector %s stopped", connector.uri)',
        'log_error("Dataspace %s failed", e, node_uri)',
        'logger.info("{} stopped".format(key[1]))',
        'logger.debug(f"{prop.bucket}/{prop.key}")',
        'logger.warning("Graph %s", graph_uri)',
        'logger.warning("Node %s", getattr(node, "uri", None))',
        'logger.info("EDC asset %s", asset_id)',
        'log_error("Failed to read %s", e, legacy_id)',
    ]
    for source in sources:
        call = ast.parse(source).body[0].value
        values = call.args if _call_name(call) != "log_error" else call.args[2:]
        assert [n for v in values for n in _unsafe_names(v)], source
    safe = (
        ast.parse(
            'logger.info("Connector %s, %s", node_ref(self.uri), '
            '", ".join(node_ref(u) for u in listed))'
        )
        .body[0]
        .value
    )
    assert [n for v in safe.args for n in _unsafe_names(v)] == []


def test_node_ref_is_a_sha256_prefix_and_stable():
    uri = PREFIX + "ntl-demo-mqtt"
    expected = hashlib.sha256(uri.encode("utf-8")).hexdigest()[:12]
    assert node_ref(uri) == expected
    assert node_ref(uri) == node_ref(uri)
    assert USERNAME not in node_ref(uri)
    assert node_ref(None) == "<none>"


# --- The smoke test's lines, on stand-ins -----------------------------------


class FakeClient:
    def __init__(self, *args, **kwargs):
        pass

    def username_pw_set(self, username, password):
        pass

    def subscribe(self, topic):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass


class StatusKG:
    """Takes status writes and loads nothing."""

    def set_connection_status(self, uri, is_connected):
        pass

    def set_node_flag(self, *args, **kwargs):
        pass

    def load_node_by_uri(self, uri, **kwargs):
        return None


def _assert_no_names(caplog, *uris):
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert logged, "nothing was logged"
    assert USERNAME not in logged
    assert WORKSPACE not in logged
    for uri in uris:
        assert node_ref(uri) in logged


def test_mqtt_lines_name_no_username(monkeypatch, caplog):
    monkeypatch.setattr(connector_mqtt.mqtt, "Client", FakeClient)
    kg = StatusKG()
    uri = PREFIX + "ntl-demo-mqtt"
    property_uri = PREFIX + "ntl-climate-chamber-cc01-temperature"
    connector = MQTTConnector(host="broker.invalid", uri=uri, kg_connector=kg)
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        connector.attach(
            MQTTProperty(
                uri=property_uri,
                topic="nordic-test-lab/cc01/climate",
                path_or_code="temperature",
                kg_connector=kg,
            )
        )
        connector._on_connect(connector.client, None, None, 0)
        connector._on_disconnect(connector.client, None, None, 0, None)
        connector.stop()
    _assert_no_names(caplog, uri, property_uri)


class ReachableEDC(StandInEDC):
    """Also answers the health check's asset query (no offset)."""

    def post(self, path, json=None, **kwargs):
        if path == "/v3/assets/request" and "offset" not in json:
            self._call("POST", path)
            return types.SimpleNamespace(status_code=200, json=lambda: [])
        return super().post(path, json=json, **kwargs)


@pytest.mark.parametrize("listed", [False, True])
def test_dataspace_lines_name_no_username(monkeypatch, caplog, listed):
    dataspace = PREFIX + "smoke-dataspace"
    node = PREFIX + "ntl-climate-chamber-cc01"
    monkeypatch.setattr(edc_test, "DS", dataspace)
    monkeypatch.setattr(edc_test, "WS", PREFIX.rstrip("/"))
    monkeypatch.setattr(edc_test, "NODE", node)
    offer = _offer()
    offer["@id"] = offer["dataAddress"]["name"] = edc_test.edc_asset_id(
        node, dataspace, PREFIX.rstrip("/")
    )
    connector = _connector(ReachableEDC(offer))
    connector.kg_connector = StatusKG()
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        connector.start()
        if listed:
            connector.unpublish_node(node)
        else:
            connector.sync(types.SimpleNamespace(dataspaceAssets=[]))
        connector.stop()
    _assert_no_names(caplog, dataspace)


class OtherIdEDC(ReachableEDC):
    """An EDC whose answers and inventory hold ids SINDIT did not make: a
    publish answers the node URI as the asset's ``@id``."""

    def post(self, path, json=None, **kwargs):
        if path == "/v3/assets":
            self._call("POST", path)
            return types.SimpleNamespace(
                status_code=200, json=lambda: {"@id": json["properties"]["name"]}
            )
        if path == "/v3/contractdefinitions":
            self._call("POST", path)
            return types.SimpleNamespace(status_code=200, json=lambda: {})
        return super().post(path, json=json, **kwargs)


def test_edc_ids_it_did_not_make_are_logged_by_reference(monkeypatch, caplog):
    """An EDC id is logged as it is only when SINDIT made it (a hash):
    a publish whose answer names the node URI as the id, and an inventory
    asset with a URI as its id whose read fails (the client's error text is
    logged too), name no username."""
    from sindit.dataspace import connector_dataspace
    from sindit.dataspace.edc_mapping import id_for_log, path_for_log

    dataspace = PREFIX + "smoke-dataspace"
    node = PREFIX + "ntl-climate-chamber-cc01"
    other_id = f"sindit-{USERNAME}-{WORKSPACE}"  # the prefix only
    monkeypatch.setattr(edc_test, "DS", dataspace)
    monkeypatch.setattr(edc_test, "WS", PREFIX.rstrip("/"))
    monkeypatch.setattr(edc_test, "NODE", node)
    monkeypatch.setattr(connector_dataspace, "is_publishable", lambda node: True)
    monkeypatch.setattr(
        connector_dataspace,
        "build_http_asset",
        lambda node, **kwargs: {"@id": "x", "properties": {"name": node.uri}},
    )
    stray = _offer()  # this dataspace's data address, under another id
    stray["@id"] = other_id
    edc = OtherIdEDC(stray)
    edc.failing.add("/v3/assets/" + other_id)
    connector = _connector(edc)
    connector.kg_connector = StatusKG()
    with caplog.at_level(logging.DEBUG, logger="sindit"):
        assert connector.publish_node(types.SimpleNamespace(uri=node)) == node
        connector.sync(types.SimpleNamespace(dataspaceAssets=[]))
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert id_for_log(node) in logged and id_for_log(other_id) in logged
    assert "Failed to read orphan asset" in logged
    assert USERNAME not in logged and WORKSPACE not in logged
    asset_id = edc_test.edc_asset_id(node, dataspace, PREFIX.rstrip("/"))
    assert id_for_log(asset_id) == asset_id
    assert path_for_log("/v3/assets/" + asset_id) == "/v3/assets/" + asset_id
    assert path_for_log("/v3/assets/" + node) == "/v3/assets/" + id_for_log(node)


def test_ai_invoker_threads_are_named_by_reference():
    """A handler with ``%(threadName)s`` shows the AI invoker's threads."""
    import threading

    from sindit.ai_inference.ai_model_invoker import AIModelInvoker

    uri = PREFIX + "ai-deployment"
    invoker = AIModelInvoker(
        deployment_node=types.SimpleNamespace(uri=uri), kg_connector=StatusKG()
    )
    invoker.start()
    try:
        worker = invoker._executor.submit(lambda: threading.current_thread().name)
        names = [invoker.thread.name, worker.result(timeout=10)]
    finally:
        invoker.stop()
    for name in names:
        assert node_ref(uri) in name
        assert USERNAME not in name and WORKSPACE not in name
