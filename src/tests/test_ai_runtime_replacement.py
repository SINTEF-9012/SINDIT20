"""AI runtime replacement without waiting under the global lock (B6.9).

Before:
- replacing an inference property's invoker, or a deployment's, retired and
  stopped the old one while holding the AI registry lock, so a step of the
  old invoker that was storing its result kept every AI change of every
  workspace waiting (B2.2's follow-up);
- two saves of the same AI node built the invoker from the node each request
  had saved, in the order the runtime updates ran: one that reached the
  update later with older settings installed them (B2.2's follow-up).

The API modules, the in-memory knowledge graph and the two workspaces are
those of test_workspace_isolation.py (``ai``: invokers do not poll; a step
is run by the test).
"""

import threading

import pytest

import tests.test_workspace_isolation as isolation
from sindit.ai_inference.ai_inference_property_invoker import (
    AIInferencePropertyInvoker,
)
from sindit.ai_inference.ai_model_invoker import AIModelInvoker
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.knowledge_graph.ai_inference_model import AIInferenceProperty
from sindit.knowledge_graph.kg_connector import SINDITKGConnector

# Fixtures: the API modules with stand-ins, both workspaces seeded, AI
# deployments with endpoints, write routes of one workspace overlapping.
api = isolation.api
fresh = isolation.fresh
seeded = isolation.seeded
ai = isolation.ai
unordered_writes = isolation.unordered_writes

DEPLOYMENT = isolation.DEPLOYMENT
PREDICTION = isolation.PREDICTION
OTHER = isolation.EX + "other-prediction"
WAIT = 5  # seconds a change that should not wait may take at most


class WatchedLock:
    """A lock that sets ``waited_for`` when someone waits for it."""

    def __init__(self, waited_for: threading.Event):
        self._lock = threading.Lock()
        self.waited_for = waited_for

    def acquire(self, blocking=True, timeout=-1):
        if self._lock.acquire(blocking=False):
            return True
        self.waited_for.set()
        return self._lock.acquire(blocking, timeout)

    def release(self):
        self._lock.release()

    __enter__ = acquire

    def __exit__(self, *exc):
        self.release()


@pytest.fixture
def env(ai, monkeypatch):
    """Both workspaces have two predictions on their deployment; a model
    call answers at once unless a test says otherwise."""
    api = ai
    for user in isolation.USERS:
        kg = isolation._in_graph(api, user)
        for uri in (PREDICTION, OTHER):
            kg.save_node(_prediction(uri))
    monkeypatch.setattr(AIModelInvoker, "invoke", lambda self, data: {"v": 1})
    return api


def _prediction(uri, **fields):
    return AIInferenceProperty(
        uri=uri,
        label="prediction",
        inferenceDeployment=URIRefNode(uri=DEPLOYMENT),
        **fields,
    )


def _deployment_invoker(api, user="alice") -> AIModelInvoker:
    kg = isolation._in_graph(api, user)
    return api.setup_ai.update_deployment_invoker(
        kg.load_node_by_uri(DEPLOYMENT), username=user, kg_connector=kg
    )


def _property_invoker(api, user="alice", uri=PREDICTION):
    kg = isolation._in_graph(api, user)
    return api.setup_ai.update_inference_property_node(
        kg.load_node_by_uri(uri, depth=2), username=user, kg_connector=kg
    )


def _in_thread(fn, *args, **kwargs) -> threading.Thread:
    thread = threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True)
    thread.start()
    return thread


def _finishes(fn, *args, **kwargs) -> bool:
    thread = _in_thread(fn, *args, **kwargs)
    thread.join(WAIT)
    return not thread.is_alive()


def _other_ai_changes(api) -> dict:
    """AI changes of another property of Alice's workspace, and of Bob's
    workspace: none may wait for a step of Alice's prediction."""
    return {
        "Alice's other prediction": lambda: _property_invoker(api, uri=OTHER),
        "Alice's other prediction removed": lambda: (
            api.setup_ai.remove_inference_property_node(
                OTHER, kg_connector=isolation._in_graph(api, "alice")
            )
        ),
        "Bob's deployment": lambda: _deployment_invoker(api, "bob"),
        "Bob's prediction": lambda: _property_invoker(api, "bob"),
    }


# --- (1) a step in progress holds up no other AI change -------------------


@pytest.mark.parametrize("replaced", ["property", "deployment"])
def test_a_result_being_stored_holds_up_no_other_ai_change(env, monkeypatch, replaced):
    """Alice's prediction is storing a result (GraphDB is slow) while the
    prediction, or its deployment, is replaced: the replacement waits for
    that result, and every other AI change goes ahead meanwhile."""
    api = env
    deployment = _deployment_invoker(api)
    waited_for = threading.Event()  # a lock the step holds
    deployment.status_lock = WatchedLock(waited_for)
    storing, release = threading.Event(), threading.Event()
    real_store = AIInferencePropertyInvoker.update_property_value_to_kg

    def store(self, *args, **kwargs):
        if self.uri == PREDICTION and not release.is_set():
            storing.set()
            release.wait(4 * WAIT)
        return real_store(self, *args, **kwargs)

    monkeypatch.setattr(
        AIInferencePropertyInvoker, "update_property_value_to_kg", store
    )
    old = _property_invoker(api)
    old._store_lock = WatchedLock(waited_for)
    _property_invoker(api, uri=OTHER)  # replaced and removed below
    step = _in_thread(old.update_value, deployment)
    assert storing.wait(WAIT)

    if replaced == "property":
        replacement = _in_thread(_property_invoker, api)
    else:
        replacement = _in_thread(_deployment_invoker, api)
    try:
        assert waited_for.wait(WAIT)  # for the result being stored
        for change, run in _other_ai_changes(api).items():
            assert _finishes(run), f"{change} waited for Alice's step"
    finally:
        release.set()
    replacement.join(WAIT)
    step.join(WAIT)
    assert not replacement.is_alive() and not step.is_alive()

    assert old.retired and old.connector is None
    key = isolation._key(api, "alice", PREDICTION)
    new = api.setup_ai.ai_inference_properties[key]
    assert new is not old and not new.retired
    if replaced == "deployment":
        assert deployment.retired and deployment.thread is None
        running = api.setup_ai.ai_model_invokers[
            isolation._key(api, "alice", DEPLOYMENT)
        ]
        assert running is not deployment and new.connector is running
    else:
        assert new.connector is deployment
        assert deployment._observers[PREDICTION] is new


def test_a_hanging_model_call_holds_up_no_ai_change(env, monkeypatch):
    """The model endpoint does not answer Alice's prediction: replacing the
    prediction, and every other AI change, goes ahead meanwhile; the late
    answer is not stored."""
    api = env
    deployment = _deployment_invoker(api)
    calling, release = threading.Event(), threading.Event()

    def invoke(self, data):
        if not release.is_set():
            calling.set()
            release.wait(4 * WAIT)
        return {"v": "late"}

    monkeypatch.setattr(AIModelInvoker, "invoke", invoke)
    stored_by = []
    real_store = AIInferencePropertyInvoker.update_property_value_to_kg

    def store(self, *args, **kwargs):
        stored_by.append(self)
        return real_store(self, *args, **kwargs)

    monkeypatch.setattr(
        AIInferencePropertyInvoker, "update_property_value_to_kg", store
    )
    old = _property_invoker(api)
    step = _in_thread(old.update_value, deployment)
    try:
        assert calling.wait(WAIT)
        assert _finishes(_property_invoker, api)
        for change, run in _other_ai_changes(api).items():
            assert _finishes(run), f"{change} waited for the model call"
    finally:
        release.set()
    step.join(WAIT)

    assert not step.is_alive()
    assert old.retired and old not in stored_by


# --- (2) of two racing saves, the later settings run ----------------------


def _race(api, monkeypatch, path, field, first, second):
    """Alice saves ``path`` with ``field`` = ``first``; before that request
    updates the runtime, a second one saves ``second`` and updates it (the
    write routes overlap: ``unordered_writes``)."""
    saved, go_on = threading.Event(), threading.Event()
    real_save = SINDITKGConnector.save_node

    def save_node(self, node, *args, **kwargs):
        result = real_save(self, node, *args, **kwargs)
        if getattr(node, field, None) == first:
            saved.set()
            assert go_on.wait(WAIT)
        return result

    monkeypatch.setattr(SINDITKGConnector, "save_node", save_node)

    def post(value):
        body = {"uri": PREDICTION, "inferenceDeployment": {"uri": DEPLOYMENT}}
        if path == "/ai_deployment/deployment":
            body = {"uri": DEPLOYMENT}
        response = api.client.post(
            path, json={**body, field: value}, headers=isolation._auth(api, "alice")
        )
        assert response.status_code == 200, response.text

    earlier = _in_thread(post, first)
    assert saved.wait(WAIT)
    post(second)
    go_on.set()
    earlier.join(WAIT)
    assert not earlier.is_alive()


def test_of_two_racing_deployment_saves_the_later_runs(
    env, monkeypatch, unordered_writes
):
    api = env
    first, second = "http://first.invalid/predict", "http://second.invalid/predict"

    _race(api, monkeypatch, "/ai_deployment/deployment", "endpointUrl", first, second)

    key = isolation._key(api, "alice", DEPLOYMENT)
    assert api.setup_ai.ai_model_invokers[key].deployment_node.endpointUrl == second
    stored = isolation._in_graph(api, "alice").load_node_by_uri(DEPLOYMENT)
    assert stored.endpointUrl == second


def test_of_two_racing_property_saves_the_later_runs(
    env, monkeypatch, unordered_writes
):
    api = env
    _deployment_invoker(api)

    _race(api, monkeypatch, "/ai_inference/property", "updateInterval", 5, 7)

    key = isolation._key(api, "alice", PREDICTION)
    assert api.setup_ai.ai_inference_properties[key].update_interval == 7
    stored = isolation._in_graph(api, "alice").load_node_by_uri(PREDICTION)
    assert stored.updateInterval == 7
