"""Runtime invoker for an external AI model prediction endpoint.

``AIModelInvoker`` extends ``Connector`` so it can use the existing
observer pattern: attached ``AIInferencePropertyInvoker`` objects
(``Property`` subclasses) receive ``update_value()`` calls on each poll.

Supported endpoint types
------------------------
``generic`` (default)
    ``{"inputs": [input_dict]}`` — works with most custom FastAPI/Flask
    servers.
``mlflow``
    ``{"dataframe_records": [input_dict]}`` — MLflow Model Server
    ``POST /invocations``.
``triton``
    NVIDIA Triton HTTP v2: each key/value becomes a named FP32 tensor.
``huggingface``
    ``{"inputs": input_dict}`` — HF Inference API
    (``POST https://api-inference.huggingface.co/models/<model-id>``).
    Also works with locally served HF pipelines.
``tensorflow-serving``
    ``{"instances": [input_dict]}`` — TensorFlow Serving REST API
    ``POST /v1/models/<model>:predict``.
``torchserve``
    Raw ``input_dict`` body — TorchServe ``POST /predictions/<model>``.
    The custom handler receives the dict directly.
``bentoml``
    Raw ``input_dict`` body — BentoML Service endpoint.
    The service's input schema deserialises the JSON body directly.
``seldon``
    ``{"data": {"names": [...], "ndarray": [[...]]}}`` — Seldon Core
    ``POST /api/v1.0/predictions``.

New endpoint types can be added by extending ``_build_payload`` without
changing the observer or lifecycle machinery.
"""

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from sindit.connectors.connector import Connector
from sindit.knowledge_graph.ai_deployment_model import AIModelDeployment
from sindit.knowledge_graph.kg_connector import SINDITKGConnector
from sindit.util import outbound
from sindit.util.log import log_error, logger, node_ref, redact_url

# Polls of one deployment's properties that run at the same time: a slow
# model call of one property does not hold up the others (BE-41).
POLL_WORKERS = 4


class AIModelInvoker(Connector):
    """Connector that periodically notifies attached AI inference properties,
    each at its own interval (the property's ``updateInterval``, BE-41).

    Parameters
    ----------
    deployment_node:
        The ``AIModelDeployment`` KG node supplying ``endpointUrl``,
        ``endpointType``, and ``isActive``.
    api_key:
        Resolved secret value (retrieved from the vault by the setup layer).
        Never logged or persisted.
    uri:
        KG URI of the deployment node, used as the invoker's identity key.
    kg_connector:
        Used to persist ``isActive`` back to the KG.
    update_interval:
        Poll interval in seconds of an attached property without one of its
        own (``update_interval``).  Defaults to 60.
    """

    def __init__(
        self,
        deployment_node,
        api_key: str | None = None,
        uri: str | None = None,
        kg_connector: SINDITKGConnector | None = None,
        update_interval: int = 60,
    ):
        super().__init__()
        self.deployment_node = deployment_node
        self._api_key = api_key
        self.uri = uri or str(deployment_node.uri)
        self.kg_connector = kg_connector
        self.update_interval = update_interval

        self.thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        # Set when the poll loop should look at its schedule again before
        # its wait ends (a property was attached, or the invoker stops).
        self._wake = threading.Event()
        # Monotonic seconds, for the poll schedule.
        self._clock = time.monotonic
        # The poll schedule (held by ``_schedule_lock``): when each attached
        # property is due next, and the URIs of the properties being polled
        # now (a property saved again during its poll waits for it).
        self._schedule_lock = threading.Lock()
        self._next_due: dict = {}
        self._in_flight: set = set()
        self._executor = self._new_executor()

    # ------------------------------------------------------------------
    # Connector lifecycle
    # ------------------------------------------------------------------

    def attach(self, property) -> None:
        """Attach ``property``; it is due at once (the poll loop wakes)."""
        super().attach(property)
        self._wake.set()

    def _new_executor(self) -> ThreadPoolExecutor:
        return ThreadPoolExecutor(
            max_workers=POLL_WORKERS, thread_name_prefix=f"ai-poll-{node_ref(self.uri)}"
        )

    def start(self, **kwargs) -> None:
        """Start background polling and mark the deployment as active."""
        self._stop_event.clear()
        if self.thread is None:
            # A new schedule (and pool, the old one is shut down on stop).
            with self._schedule_lock:
                self._next_due.clear()
                self._in_flight.clear()
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = self._new_executor()
        self._persist_is_active(True)

        self.thread = threading.Thread(
            target=self._poll_loop,
            name=f"ai-invoker-{node_ref(self.uri)}",
            daemon=True,
        )
        self.thread.start()
        logger.info("AIModelInvoker started for deployment %s", node_ref(self.uri))

    def stop(self, **kwargs) -> None:
        """Stop background polling and mark the deployment as inactive."""
        if self.thread is not None:
            self._stop_event.set()
            self._wake.set()
            self.thread.join(timeout=5)
            self.thread = None
        # Polls not started yet are dropped; one in progress ends on its own
        # (a retired invoker stores no result).
        self._executor.shutdown(wait=False, cancel_futures=True)

        no_update = kwargs.get("no_update_connection_status", False)
        if not no_update:
            self._persist_is_active(False)

        logger.info("AIModelInvoker stopped for deployment %s", node_ref(self.uri))

    def _poll_loop(self) -> None:
        """Background thread: start a poll of each attached property that is
        due, then wait until the next one is (BE-41). A property is due when
        it is attached (at once), then each time its ``update_interval``
        (else this invoker's) has passed since its last poll started; it is
        not polled again while a poll of it runs. Polls run in this
        invoker's pool, without ``observers_lock``."""
        while not self._stop_event.is_set():
            try:
                wait = self._poll_due()
            except Exception as exc:
                log_error("AIModelInvoker %s: poll error", exc, node_ref(self.uri))
                wait = self.update_interval
            if self._stop_event.is_set():
                break
            # Event.wait takes no more than TIMEOUT_MAX; a later due time
            # is kept and waited for again.
            self._wake.wait(min(wait, threading.TIMEOUT_MAX))
            self._wake.clear()

    def _poll_due(self) -> float:
        """Start a poll of each attached property that is due and not being
        polled. Returns the seconds until the next one is due."""
        now = self._clock()
        with self.observers_lock:
            attached = list(self._observers.values())
        with self._schedule_lock:
            attached_set = set(attached)
            for gone in [p for p in self._next_due if p not in attached_set]:
                del self._next_due[gone]
            due = []
            for observer in attached:
                uri = str(observer.uri)
                if uri not in self._in_flight and (
                    self._next_due.get(observer, now) <= now
                ):
                    self._in_flight.add(uri)
                    due.append(observer)
        for index, observer in enumerate(due):
            try:
                if self._stop_event.is_set():
                    raise RuntimeError("stopped")
                self._executor.submit(self._poll_one, observer)
            except RuntimeError:
                # Stopped (or the pool was shut down): no more polls.
                with self._schedule_lock:
                    self._in_flight.difference_update(str(o.uri) for o in due[index:])
                break
        with self._schedule_lock:
            waiting = [
                due_at
                for observer, due_at in self._next_due.items()
                if str(observer.uri) not in self._in_flight
            ]
        if not waiting:
            # None to wait for: an attach or an ending poll wakes the loop.
            return self.update_interval
        return max(0.0, min(waiting) - self._clock())

    def _poll_one(self, observer) -> None:
        """One poll of ``observer``; then it is due again after its interval
        (read after the poll, which reads the property's interval)."""
        started = self._clock()
        try:
            with self.observers_lock:
                attached = self._observers.get(observer.uri) is observer
            if not attached or getattr(observer, "retired", False) or self.retired:
                # Detached or replaced (or this invoker) while queued: no
                # model call.
                return
            logger.debug(
                "AIModelInvoker %s: notifying %s",
                node_ref(self.uri),
                node_ref(observer.uri),
            )
            observer.update_value(self)
        except Exception as exc:
            log_error(
                "AIModelInvoker %s: failed to notify %s",
                exc,
                node_ref(self.uri),
                node_ref(observer.uri),
            )
        finally:
            interval = getattr(observer, "update_interval", None)
            with self._schedule_lock:
                self._in_flight.discard(str(observer.uri))
                self._next_due[observer] = started + (interval or self.update_interval)
            self._wake.set()

    # ------------------------------------------------------------------
    # Prediction request
    # ------------------------------------------------------------------

    def invoke(self, input_data: dict) -> dict:
        """POST ``input_data`` to the model endpoint and return the JSON response.

        Parameters
        ----------
        input_data:
            Feature name → value dict assembled from input SINDIT properties.

        Returns
        -------
        dict
            Parsed JSON response from the model server.

        Raises
        ------
        ValueError
            When the deployment node has no ``endpointUrl``.
        requests.HTTPError
            When the model server returns a non-2xx status (a redirect is
            not followed, BE-69).
        DestinationRefused
            When the endpoint is not an allowed http(s) destination.
        """
        endpoint_url = str(getattr(self.deployment_node, "endpointUrl", "") or "")
        if not endpoint_url:
            raise ValueError(
                f"AIModelDeployment {self.uri} has no endpointUrl configured"
            )

        endpoint_type = str(
            getattr(self.deployment_node, "endpointType", None) or "generic"
        ).lower()

        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        payload = self._build_payload(endpoint_type, input_data)

        # Without a query: it can hold the endpoint's key (BE-31).
        logger.debug(
            "AIModelInvoker %s: POST %s", node_ref(self.uri), redact_url(endpoint_url)
        )
        # Only to an allowed address, checked when connecting; a redirect is
        # not followed: it could lead anywhere, and the answer is stored and
        # returned to the user (BE-69).
        response = outbound.checked_requests.post(
            endpoint_url,
            headers=headers,
            data=json.dumps(payload),
            timeout=30,
            allow_redirects=False,
        )
        response.raise_for_status()
        if 300 <= response.status_code < 400:
            raise requests.HTTPError(
                f"Model endpoint answered HTTP {response.status_code};"
                " redirects are not followed",
                response=response,
            )
        return response.json()

    def check_destination(self) -> None:
        outbound.check_url(getattr(self.deployment_node, "endpointUrl", None))

    @staticmethod
    def _build_payload(endpoint_type: str, input_data: dict) -> dict:
        """Format ``input_data`` for the given endpoint protocol."""

        if endpoint_type == "mlflow":
            # MLflow Model Server: POST /invocations
            # https://mlflow.org/docs/latest/deployment/deploy-model-locally.html
            return {"dataframe_records": [input_data]}

        if endpoint_type == "triton":
            # NVIDIA Triton Inference Server HTTP v2 API (simplified)
            # Each feature becomes a named scalar FP32 tensor.
            # https://docs.nvidia.com/deeplearning/triton-inference-server/user-guide/docs/protocol/extension_binary_data.html
            inputs = [
                {
                    "name": key,
                    "shape": [1, 1],
                    "datatype": "FP32",
                    "data": [[value]],
                }
                for key, value in input_data.items()
            ]
            return {"inputs": inputs}

        if endpoint_type == "huggingface":
            # Hugging Face Inference API
            # POST https://api-inference.huggingface.co/models/<model-id>
            # Also works with locally served HF pipelines.
            # https://huggingface.co/docs/api-inference/index
            #
            # Single-input mapping (most text/image/audio models):
            #   inputMapping = {"inputs": "urn:...text_prop"}
            #   → {"inputs": "the text value"}
            #
            # Multi-input mapping (tabular models):
            #   inputMapping = {"temperature": "urn:...t", "rpm": "urn:...r"}
            #   → {"inputs": {"temperature": 42.3, "rpm": 1200}}
            if len(input_data) == 1:
                return {"inputs": list(input_data.values())[0]}
            return {"inputs": input_data}

        if endpoint_type == "tensorflow-serving":
            # TensorFlow Serving REST API
            # POST /v1/models/<model>:predict
            # https://www.tensorflow.org/tfx/serving/api_rest
            return {"instances": [input_data]}

        if endpoint_type == "torchserve":
            # TorchServe Management/Inference API
            # POST /predictions/<model>
            # The custom handler receives the raw JSON body; no standard wrapper.
            # https://pytorch.org/serve/inference_api.html
            return input_data

        if endpoint_type == "bentoml":
            # BentoML Service endpoint
            # The service's input schema deserialises the JSON body directly.
            # https://docs.bentoml.com/en/latest/
            return input_data

        if endpoint_type == "seldon":
            # Seldon Core V1 prediction protocol
            # POST /api/v1.0/predictions
            # https://docs.seldon.io/projects/seldon-core/en/latest/reference/apis/index.html
            names = list(input_data.keys())
            values = [list(input_data.values())]
            return {"data": {"names": names, "ndarray": values}}

        # generic (default): works with most custom FastAPI/Flask servers
        return {"inputs": [input_data]}

    # ------------------------------------------------------------------
    # Connection-status persistence
    # ------------------------------------------------------------------

    def update_connection_status(self, is_connected: bool) -> None:
        """Persist ``isActive`` on the deployment node in the KG."""
        self._persist_is_active(is_connected)

    def _persist_is_active(self, is_active: bool) -> None:
        """Only ``isActive``, in one update that writes nothing if the
        deployment is not stored; a retired invoker (replaced or removed)
        writes nothing (checked under ``status_lock``)."""
        with self.status_lock:
            if self.retired:
                return
            self.is_connected = is_active
            if self.kg_connector is None:
                return
            self._set_active(is_active)

    def _set_active(self, is_active: bool) -> None:
        try:
            self.kg_connector.set_node_flag(
                self.uri,
                AIModelDeployment.CLASS_URI,
                AIModelDeployment.mapping["isActive"],
                is_active,
            )
        except Exception as exc:
            log_error(
                "AIModelInvoker %s: could not persist isActive=%s",
                exc,
                node_ref(self.uri),
                is_active,
                level=logging.WARNING,
            )
