"""AI inference reports failures and polls at each property's interval
(B3.11: BE-40, BE-41).

Before:
- an inference step that failed (model endpoint down, an error answer, no
  value at ``responseField``, ...) was only logged, so on-demand inference
  (``POST /ai_inference/invoke``) read the stored value back and answered 200
  with the old value and timestamp as a fresh result;
- a deployment's invoker polled every 60 s whatever the properties'
  ``updateInterval``: it read the interval from the deployment node, which
  has no such field.

The ``SINDITKGConnector`` runs its SPARQL on an in-memory rdflib dataset (as
in test_background_writes.py); the model endpoint is replaced (``invoke`` or
``requests.post``), and the poll loop runs on a fake clock. The route is
tested over HTTP in test_workspace_isolation.py.
"""

import types
from pathlib import Path

import pytest
import requests
from rdflib import Dataset

import sindit.ai_inference.ai_model_invoker as ai_model_invoker_module
import sindit.knowledge_graph.kg_connector as kg_connector_module
from sindit.ai_inference.ai_inference_property_invoker import (
    DEFAULT_UPDATE_INTERVAL,
    AIInferencePropertyInvoker,
    InferenceFailed,
    update_interval_of,
)
from sindit.ai_inference.ai_model_invoker import AIModelInvoker
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.knowledge_graph.ai_inference_model import AIInferenceProperty
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

EX = "http://example.org/test#"
GRAPH = "http://sindit.sintef.no/2.0#alice/default"
DEPLOYMENT = EX + "deployment"
PREDICTION = EX + "prediction"
OTHER = EX + "other-prediction"
ENDPOINT = "http://model.invalid/predict"


@pytest.fixture(autouse=True)
def query_files(monkeypatch):
    """The query templates are read relative to the package directory."""
    monkeypatch.chdir(Path(kg_connector_module.__file__).parents[1])


class InMemoryKGService:
    """Stands in for GraphDB."""

    def __init__(self):
        self.dataset = Dataset(default_union=True)

    def graph_query(self, query, accept):
        result = self.dataset.query(query)
        if result.type == "CONSTRUCT":
            return result.graph.serialize(format="turtle")
        return result.serialize(format="csv").decode()

    def graph_update(self, update):
        self.dataset.update(update)
        return types.SimpleNamespace(ok=True, content="")


@pytest.fixture
def kg():
    kg = SINDITKGConnector(InMemoryKGService()).for_graph(GRAPH)
    kg.save_node(AIModelDeployment(uri=DEPLOYMENT, endpointUrl=ENDPOINT))
    return kg


def _prediction(kg, uri=PREDICTION, **fields):
    node = AIInferenceProperty(
        uri=uri,
        label="prediction",
        inferenceDeployment=URIRefNode(uri=DEPLOYMENT),
        **fields,
    )
    kg.save_node(node)
    return kg.load_node_by_uri(uri, depth=2)


def _invoker(kg):
    return AIModelInvoker(
        deployment_node=kg.load_node_by_uri(DEPLOYMENT),
        uri=DEPLOYMENT,
        kg_connector=kg,
    )


def _answer(status=200, body=None):
    response = requests.Response()
    response.status_code = status
    response._content = b"{}" if body is None else body
    response.url = ENDPOINT
    return response


# --- BE-40: a failed step stores nothing and says so ----------------------


@pytest.mark.parametrize(
    "post, status",
    [
        (requests.exceptions.ConnectionError("refused"), 503),
        (requests.exceptions.ReadTimeout("slow"), 503),
        (lambda: _answer(500, b'{"error": "internal detail"}'), 502),
        (lambda: _answer(200, b"not json"), 502),
        (lambda: _answer(200, b'{"other": 1}'), 502),  # nothing at responseField
    ],
)
def test_a_failed_model_call_raises_and_keeps_the_stored_value(
    kg, monkeypatch, post, status
):
    """BE-40: on-demand inference (``raise_errors``) gets an error with a
    status for the route, and a message without the endpoint's answer; the
    stored value and timestamp stay as they were."""
    node = _prediction(
        kg, propertyValue="old", responseField="predictions.0", inputMapping={}
    )
    before = kg.load_node_by_uri(PREDICTION)

    def fake_post(*args, **kwargs):
        if isinstance(post, Exception):
            raise post
        return post()

    monkeypatch.setattr(ai_model_invoker_module.requests, "post", fake_post)
    prop = AIInferencePropertyInvoker(uri=PREDICTION, kg_connector=kg)
    invoker = _invoker(kg)

    with pytest.raises(InferenceFailed) as raised:
        prop.update_value(invoker, node=node, raise_errors=True)

    assert raised.value.status_code == status
    assert "internal detail" not in str(raised.value)
    assert ENDPOINT not in str(raised.value)
    after = kg.load_node_by_uri(PREDICTION)
    assert str(after.propertyValue) == "old"
    assert after.propertyValueTimestamp == before.propertyValueTimestamp

    # A poll (no ``raise_errors``) only logs it, as before.
    prop.update_value(invoker, node=node)


@pytest.mark.parametrize(
    "fields, status",
    [
        ({"isEnabled": False}, 409),
        ({"inputMapping": {"x": "not a uri"}}, 422),
    ],
)
def test_a_step_that_calls_no_model_raises(kg, monkeypatch, fields, status):
    """A disabled property or an invalid inputMapping makes no prediction:
    on-demand inference gets an error, not the stored value."""
    node = _prediction(kg, propertyValue="old", **fields)
    invoker = _invoker(kg)
    monkeypatch.setattr(
        invoker, "invoke", lambda data: pytest.fail("the model was called")
    )
    prop = AIInferencePropertyInvoker(uri=PREDICTION, kg_connector=kg)

    with pytest.raises(InferenceFailed) as raised:
        prop.update_value(invoker, node=node, raise_errors=True)

    assert raised.value.status_code == status
    assert str(kg.load_node_by_uri(PREDICTION).propertyValue) == "old"


def test_a_result_that_cannot_be_stored_raises(kg, monkeypatch):
    """The model answered, but the write failed: an error, not success."""
    node = _prediction(kg, propertyValue="old")
    invoker = _invoker(kg)
    monkeypatch.setattr(invoker, "invoke", lambda data: {"value": 1})

    def fail(*args, **kwargs):
        raise RuntimeError("GraphDB is down")

    monkeypatch.setattr(kg, "update_node_values", fail)
    prop = AIInferencePropertyInvoker(uri=PREDICTION, kg_connector=kg)

    with pytest.raises(InferenceFailed) as raised:
        prop.update_value(invoker, node=node, raise_errors=True)

    assert raised.value.status_code == 503
    assert "GraphDB" not in str(raised.value)


def test_a_retired_invoker_raises_instead_of_storing(kg, monkeypatch):
    """A step of an invoker replaced meanwhile stores nothing and says so."""
    node = _prediction(kg, propertyValue="old")
    invoker = _invoker(kg)
    monkeypatch.setattr(invoker, "invoke", lambda data: {"value": 1})
    prop = AIInferencePropertyInvoker(uri=PREDICTION, kg_connector=kg)
    invoker.retire()

    with pytest.raises(InferenceFailed) as raised:
        prop.update_value(invoker, node=node, raise_errors=True)

    assert raised.value.status_code == 409
    assert str(kg.load_node_by_uri(PREDICTION).propertyValue) == "old"


def test_a_successful_step_stores_the_result(kg, monkeypatch):
    node = _prediction(kg, propertyValue="old", responseField="predictions.0")
    invoker = _invoker(kg)
    monkeypatch.setattr(invoker, "invoke", lambda data: {"predictions": [0.87]})
    prop = AIInferencePropertyInvoker(uri=PREDICTION, kg_connector=kg)

    prop.update_value(invoker, node=node, raise_errors=True)

    assert str(kg.load_node_by_uri(PREDICTION).propertyValue) == "0.87"


# --- BE-41: each property is polled at its own updateInterval -------------


@pytest.mark.parametrize(
    "value, seconds",
    [
        (None, DEFAULT_UPDATE_INTERVAL),
        (5, 5),
        ("5", 5),
        (0, DEFAULT_UPDATE_INTERVAL),
        (-3, DEFAULT_UPDATE_INTERVAL),
        ("soon", DEFAULT_UPDATE_INTERVAL),
        (0.2, 1),
    ],
)
def test_the_interval_of_a_property(value, seconds):
    assert update_interval_of(types.SimpleNamespace(updateInterval=value)) == seconds


def _run_polls(invoker, until):
    """Run the poll loop on a fake clock until ``until`` seconds have passed;
    returns, per property URI, the clock times it was polled at."""
    clock = [0.0]
    polled: dict = {}

    class FakeWake:
        def wait(self, seconds):
            clock[0] += seconds
            if clock[0] > until:
                invoker._stop_event.set()

        def set(self):
            pass

        def clear(self):
            pass

    for prop in list(invoker._observers.values()):
        step = prop.update_value

        def record(connector, _step=step, _uri=prop.uri, **kwargs):
            polled.setdefault(_uri, []).append(clock[0])
            _step(connector, **kwargs)

        prop.update_value = record
    invoker._clock = lambda: clock[0]
    invoker._wake = FakeWake()
    invoker._poll_loop()
    return polled


def test_a_property_is_polled_at_its_own_interval(kg, monkeypatch):
    """BE-41: a property with ``updateInterval`` 5 is polled every 5 s, one
    without every 60 s, by the same deployment invoker. The first poll reads
    the interval, so it also holds for an invoker built without the node."""
    _prediction(kg, updateInterval=5)
    _prediction(kg, uri=OTHER)
    invoker = _invoker(kg)
    calls = []
    monkeypatch.setattr(invoker, "invoke", lambda data: calls.append(data) or {})
    invoker.attach(AIInferencePropertyInvoker(uri=PREDICTION, kg_connector=kg))
    invoker.attach(AIInferencePropertyInvoker(uri=OTHER, kg_connector=kg))

    polled = _run_polls(invoker, until=60)

    assert polled[PREDICTION] == [float(t) for t in range(0, 61, 5)]
    assert polled[OTHER] == [0.0, 60.0]
    assert len(calls) == 13 + 2


def test_a_changed_interval_holds_from_the_next_poll(kg, monkeypatch):
    """The interval is read on every poll: changing it (``POST /kg/node``)
    needs no restart."""
    _prediction(kg, updateInterval=10)
    invoker = _invoker(kg)
    monkeypatch.setattr(invoker, "invoke", lambda data: {})
    prop = AIInferencePropertyInvoker(uri=PREDICTION, kg_connector=kg)
    invoker.attach(prop)
    step = AIInferencePropertyInvoker.update_value
    polls = []

    def update_value(connector, **kwargs):
        polls.append(len(polls))
        if len(polls) == 2:
            kg.update_node({"uri": PREDICTION, "updateInterval": 3})
        step(prop, connector, **kwargs)

    prop.update_value = update_value

    polled = _run_polls(invoker, until=20)

    assert polled[PREDICTION] == [0.0, 10.0, 13.0, 16.0, 19.0]


def test_a_new_property_is_polled_at_once(kg, monkeypatch):
    """Attaching a property wakes a waiting poll loop."""
    invoker = _invoker(kg)
    invoker._wake.clear()
    invoker.attach(AIInferencePropertyInvoker(uri=PREDICTION, kg_connector=kg))
    assert invoker._wake.is_set()


def test_an_invoker_without_properties_waits_its_default(kg):
    invoker = _invoker(kg)
    assert invoker._poll_due({}) == invoker.update_interval
