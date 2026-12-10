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
from concurrent.futures import Future

import pytest
from rdflib import Literal

import tests.test_workspace_isolation as isolation
from sindit.ai_inference.ai_inference_property_invoker import (
    AIInferencePropertyInvoker,
)
from sindit.ai_inference.ai_model_invoker import AIModelInvoker
from sindit.common.semantic_knowledge_graph.rdf_model import URIRefNode
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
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
DEPLOYMENT_B = isolation.EX + "deployment-b"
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
        kg.save_node(
            AIModelDeployment(uri=DEPLOYMENT_B, endpointUrl="http://b.invalid/predict")
        )
    monkeypatch.setattr(AIModelInvoker, "invoke", lambda self, data: {"v": 1})
    return api


def _prediction(uri, deployment=DEPLOYMENT, **fields):
    return AIInferenceProperty(
        uri=uri,
        label="prediction",
        inferenceDeployment=URIRefNode(uri=deployment),
        **fields,
    )


def _deployment_invoker(api, user="alice", uri=DEPLOYMENT) -> AIModelInvoker:
    kg = isolation._in_graph(api, user)
    return api.setup_ai.update_deployment_invoker(
        kg.load_node_by_uri(uri), username=user, kg_connector=kg
    )


def _property_invoker(api, user="alice", uri=PREDICTION):
    kg = isolation._in_graph(api, user)
    return api.setup_ai.update_inference_property_node(
        kg.load_node_by_uri(uri, depth=2), username=user, kg_connector=kg
    )


def _in_thread(fn, *args, name=None, **kwargs) -> Future:
    """Run ``fn`` in a thread of its own; its result or exception is the
    future's."""
    future = Future()

    def run():
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:
            future.set_exception(exc)

    threading.Thread(target=run, name=name, daemon=True).start()
    return future


def _finishes(fn, *args, **kwargs) -> bool:
    """``fn`` ends within ``WAIT`` (an exception it raises is raised)."""
    try:
        _in_thread(fn, *args, **kwargs).result(WAIT)
    except TimeoutError:
        return False
    return True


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
    replacement.result(WAIT)
    step.result(WAIT)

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
    assert step.result(WAIT) is None  # nothing stored

    assert old.retired and old not in stored_by


def test_a_moved_property_stores_after_its_old_result(env, monkeypatch):
    """Alice's prediction moves to another deployment while its old
    invoker is storing a result: a step of the new invoker stores after
    that result, so the graph keeps the new one."""
    api = env
    alice = isolation._in_graph(api, "alice")
    key = isolation._key(api, "alice", PREDICTION)
    store_lock = api.setup_ai._store_locks[key] = WatchedLock(threading.Event())
    old_deployment = _deployment_invoker(api)
    new_deployment = _deployment_invoker(api, uri=DEPLOYMENT_B)
    monkeypatch.setattr(AIModelInvoker, "invoke", lambda self, data: {"from": self.uri})
    alice.save_node(_prediction(PREDICTION, responseField="from"))
    old = _property_invoker(api)
    storing, release = threading.Event(), threading.Event()
    real_store = AIInferencePropertyInvoker.update_property_value_to_kg

    def store(self, *args, **kwargs):
        if self is old and not release.is_set():
            storing.set()
            release.wait(4 * WAIT)
        return real_store(self, *args, **kwargs)

    monkeypatch.setattr(
        AIInferencePropertyInvoker, "update_property_value_to_kg", store
    )
    old_step = _in_thread(old.update_value, old_deployment)
    assert storing.wait(WAIT)

    alice.save_node(_prediction(PREDICTION, DEPLOYMENT_B, responseField="from"))
    replacement = _in_thread(_property_invoker, api)
    try:
        assert store_lock.waited_for.wait(WAIT)  # for the old result
        new = api.setup_ai.ai_inference_properties[key]
        assert new.connector is new_deployment
        new_step = _in_thread(new.update_value, new_deployment)
        with pytest.raises(TimeoutError):
            new_step.result(1)  # waits for the old result
    finally:
        release.set()
    replacement.result(WAIT)
    old_step.result(WAIT)
    new_step.result(WAIT)

    assert str(alice.load_node_by_uri(PREDICTION).propertyValue) == DEPLOYMENT_B


def test_inputs_read_before_a_replacement_go_to_no_model(env, monkeypatch):
    """Alice's prediction is reading its inputs when it is replaced: the
    old invoker then calls no model with them."""
    api = env
    deployment = _deployment_invoker(api)
    alice = isolation._in_graph(api, "alice")
    alice.save_node(_prediction(PREDICTION, inputMapping={"x": OTHER}))
    old = _property_invoker(api)
    reading, release = threading.Event(), threading.Event()
    real_load = SINDITKGConnector.load_node_by_uri

    def load_node_by_uri(self, uri, *args, **kwargs):
        node = real_load(self, uri, *args, **kwargs)
        if str(uri) == OTHER and threading.current_thread().name == "old step":
            reading.set()
            release.wait(4 * WAIT)
        return node

    monkeypatch.setattr(SINDITKGConnector, "load_node_by_uri", load_node_by_uri)
    called_by = []
    monkeypatch.setattr(
        AIModelInvoker,
        "invoke",
        lambda self, data: called_by.append(threading.current_thread().name) or {},
    )
    step = _in_thread(old.update_value, deployment, name="old step")
    try:
        assert reading.wait(WAIT)
        assert _finishes(_property_invoker, api)
    finally:
        release.set()

    assert step.result(WAIT) is None
    assert "old step" not in called_by


def test_a_property_refresh_starts_no_deployment_a_save_has_cleared(
    env, monkeypatch, unordered_writes
):
    """A refresh of Alice's prediction finds its deployment without an
    invoker and reads it (with an endpoint); before it builds one, a save
    clears the endpoint. No invoker is started from the read, the
    deployment is inactive and the prediction waits for it."""
    api = env
    alice = isolation._in_graph(api, "alice")
    read, go_on, saved = threading.Event(), threading.Event(), threading.Event()
    real_load = SINDITKGConnector.load_node_by_uri
    real_save = SINDITKGConnector.save_node

    def load_node_by_uri(self, uri, *args, **kwargs):
        node = real_load(self, uri, *args, **kwargs)
        if str(uri) == DEPLOYMENT and threading.current_thread().name == "refresh":
            if not read.is_set():
                read.set()
                assert go_on.wait(WAIT)
        return node

    def save_node(self, node, *args, **kwargs):
        result = real_save(self, node, *args, **kwargs)
        if str(node.uri) == DEPLOYMENT:
            saved.set()
        return result

    monkeypatch.setattr(SINDITKGConnector, "load_node_by_uri", load_node_by_uri)
    monkeypatch.setattr(SINDITKGConnector, "save_node", save_node)
    started = []
    real_start = AIModelInvoker.start

    def start(self, **kwargs):
        started.append(self.deployment_node.endpointUrl)
        return real_start(self, **kwargs)

    monkeypatch.setattr(AIModelInvoker, "start", start)

    refresh = _in_thread(
        api.setup_ai.update_inference_property_node,
        alice.load_node_by_uri(PREDICTION, depth=2),
        username="alice",
        kg_connector=alice,
        reload=True,
        name="refresh",
    )
    assert read.wait(WAIT)
    save = _in_thread(
        api.client.post,
        "/ai_deployment/deployment",
        json={"uri": DEPLOYMENT},
        headers=isolation._auth(api, "alice"),
    )
    try:
        assert saved.wait(WAIT)
        try:
            save.result(1)  # done, unless it waits for the refresh
        except TimeoutError:
            pass
    finally:
        go_on.set()
    refresh.result(WAIT)
    assert save.result(WAIT).status_code == 200

    assert started == []
    assert (
        isolation._key(api, "alice", DEPLOYMENT) not in api.setup_ai.ai_model_invokers
    )
    assert api.setup_ai._orphaned_properties == {
        isolation._key(api, "alice", PREDICTION): DEPLOYMENT
    }
    assert alice.load_node_by_uri(DEPLOYMENT).isActive in (False, Literal(False))


def test_a_failed_deployment_read_leaves_the_property_waiting(env, monkeypatch):
    """Alice's prediction moves to another deployment, whose read fails:
    the old invoker is retired anyway, and the prediction is attached when
    that deployment's invoker is built."""
    api = env
    alice = isolation._in_graph(api, "alice")
    _deployment_invoker(api)
    old = _property_invoker(api)
    alice.save_node(_prediction(PREDICTION, DEPLOYMENT_B))
    real_load = SINDITKGConnector.load_node_by_uri

    def load_node_by_uri(self, uri, *args, **kwargs):
        if str(uri) == DEPLOYMENT_B:
            raise RuntimeError("GraphDB is down")
        return real_load(self, uri, *args, **kwargs)

    monkeypatch.setattr(SINDITKGConnector, "load_node_by_uri", load_node_by_uri)
    with pytest.raises(RuntimeError):
        _property_invoker(api)
    monkeypatch.setattr(SINDITKGConnector, "load_node_by_uri", real_load)

    key = isolation._key(api, "alice", PREDICTION)
    assert old.retired and old.connector is None
    assert key not in api.setup_ai.ai_inference_properties
    assert api.setup_ai._orphaned_properties == {key: DEPLOYMENT_B}
    deployment = _deployment_invoker(api, uri=DEPLOYMENT_B)
    assert api.setup_ai.ai_inference_properties[key].connector is deployment


@pytest.mark.parametrize(
    "path, body",
    [
        ("/ai_deployment/deployment", {"endpointUrl": "http://x.invalid/predict"}),
        ("/ai_inference/property", {"inferenceDeployment": {"uri": DEPLOYMENT}}),
    ],
)
def test_an_unnamed_ai_node_is_still_saved(env, path, body):
    """A create without ``uri`` (a blank node) answers 200 as before: its
    runtime is built from the body, not read again by an IRI it has not."""
    api = env
    response = api.client.post(path, json=body, headers=isolation._auth(api, "alice"))
    assert response.status_code == 200, response.text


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
    earlier.result(WAIT)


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
